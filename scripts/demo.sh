#!/usr/bin/env bash
# 手动实测脚本：
#   scripts/demo.sh overlap   $BASE_URL   —— 两次换装撞时，验证最小补时与不重叠起止秒
#   scripts/demo.sh update    $BASE_URL   —— 排程期间更新试穿时长，验证按新时长出结果
#   scripts/demo.sh stale     $BASE_URL   —— 结果发出后时长变化，验证 stale 与重排提示
#   scripts/demo.sh insert    $BASE_URL   —— 两条提示之间插一条，验证引用顺延与按新号排程
#   scripts/demo.sh reject    $BASE_URL   —— 删除被引用的提示，验证 409 与受影响换装列表
#   scripts/demo.sh conflict  $BASE_URL   —— 取表后只改试穿时长，验证草稿不过期且时长保留
set -euo pipefail

BASE="${2:-http://127.0.0.1:8000}"
j() { python3 -c "import sys,json;print(json.dumps(json.load(sys.stdin),ensure_ascii=False,indent=2))"; }
pyjson() { python3 -c "import sys,json;d=json.load(sys.stdin);print($1)"; }
wait_job() {
  local id="$1"
  for _ in $(seq 1 100); do
    body="$(curl -s "$BASE/api/schedules/$id")"
    st="$(printf '%s' "$body" | pyjson "d['status']")"
    if [ "$st" != "pending" ] && [ "$st" != "running" ]; then printf '%s' "$body"; return 0; fi
    sleep 0.1
  done
  echo "job $id timed out" >&2; return 1
}

seed() {
  # clean slate for repeatable manual runs
  for id in $(curl -s "$BASE/api/changes" | pyjson "' '.join(str(c['id']) for c in d)"); do
    curl -s -X DELETE "$BASE/api/changes/$id" >/dev/null
  done
  curl -s -X PUT "$BASE/api/cues" -H 'Content-Type: application/json' \
    -d '{"cues":[{"scheduled_second":0,"extra_cap":20},{"scheduled_second":20,"extra_cap":20},{"scheduled_second":50,"extra_cap":20}]}' >/dev/null
}

ctx() { curl -s "$BASE/api/cues/revision"; }
revision_of() { pyjson "d['revision']"; }

case "${1:-}" in
  overlap)
    seed
    curl -s -X POST "$BASE/api/changes" -H 'Content-Type: application/json' \
      -d '{"actor":"甲","exit_cue":1,"return_cue":3,"duration_seconds":30}' | j
    curl -s -X POST "$BASE/api/changes" -H 'Content-Type: application/json' \
      -d '{"actor":"乙","exit_cue":1,"return_cue":3,"duration_seconds":30}' | j
    jid="$(curl -s -X POST "$BASE/api/schedules" | pyjson "d['id']")"
    wait_job "$jid" | j
    ;;
  update)
    seed
    cid="$(curl -s -X POST "$BASE/api/changes" -H 'Content-Type: application/json' \
      -d '{"actor":"甲","exit_cue":1,"return_cue":3,"duration_seconds":40}' \
      | pyjson "d['id']")"
    jid="$(curl -s -X POST "$BASE/api/schedules" | pyjson "d['id']")"
    echo ">> 排程进行中，把试穿时长从 40s 改为 55s"
    curl -s -X PATCH "$BASE/api/changes/$cid" -H 'Content-Type: application/json' \
      -d '{"duration_seconds":55}' | j
    wait_job "$jid" | j
    ;;
  stale)
    seed
    cid="$(curl -s -X POST "$BASE/api/changes" -H 'Content-Type: application/json' \
      -d '{"actor":"甲","exit_cue":1,"return_cue":3,"duration_seconds":40}' \
      | pyjson "d['id']")"
    jid="$(curl -s -X POST "$BASE/api/schedules" | pyjson "d['id']")"
    wait_job "$jid" >/dev/null
    echo ">> 结果已发出，把试穿时长改为 55s"
    curl -s -X PATCH "$BASE/api/changes/$cid" -H 'Content-Type: application/json' \
      -d '{"duration_seconds":55}' >/dev/null
    curl -s "$BASE/api/schedules/$jid" | j
    echo ">> 重新排程"
    nid="$(curl -s -X POST "$BASE/api/schedules" | pyjson "d['id']")"
    wait_job "$nid" | j
    ;;
  insert)
    seed
    curl -s -X POST "$BASE/api/changes" -H 'Content-Type: application/json' \
      -d '{"actor":"甲","exit_cue":2,"return_cue":3,"duration_seconds":20}' | j
    rev="$(ctx | revision_of)"
    echo ">> 取表版次 $rev；在提示 1 与 2 之间插入一条 10s 的新提示"
    body="$(python3 - "$rev" <<'PY'
import json, sys
rev = int(sys.argv[1])
print(json.dumps({"revision": rev, "cues": [
    {"original_id": 1, "scheduled_second": 0,  "extra_cap": 20},
    {"original_id": None, "scheduled_second": 10, "extra_cap": 20},
    {"original_id": 2, "scheduled_second": 20, "extra_cap": 20},
    {"original_id": 3, "scheduled_second": 50, "extra_cap": 20},
]}, ensure_ascii=False))
PY
)"
    curl -s -X POST "$BASE/api/cues/revision" -H 'Content-Type: application/json' -d "$body" | j
    echo ">> 换装已改为新编号（离台 3 / 返场 4），按新提示表排程"
    jid="$(curl -s -X POST "$BASE/api/schedules" | pyjson "d['id']")"
    wait_job "$jid" | j
    ;;
  reject)
    seed
    curl -s -X POST "$BASE/api/changes" -H 'Content-Type: application/json' \
      -d '{"actor":"甲","exit_cue":1,"return_cue":3,"duration_seconds":10}' | j
    rev="$(ctx | revision_of)"
    echo ">> 删除仍被换装引用的提示 3（期望 409 + affected_changes）"
    body="$(python3 - "$rev" <<'PY'
import json, sys
print(json.dumps({"revision": int(sys.argv[1]), "cues": [
    {"original_id": 1, "scheduled_second": 0,  "extra_cap": 20},
    {"original_id": 2, "scheduled_second": 20, "extra_cap": 20},
]}, ensure_ascii=False))
PY
)"
    curl -s -o /tmp/reject_body.json -w 'HTTP %{http_code}\n' \
      -X POST "$BASE/api/cues/revision" -H 'Content-Type: application/json' -d "$body"
    cat /tmp/reject_body.json | j
    echo ">> 原表与引用保持原样"
    curl -s "$BASE/api/cues" | j
    curl -s "$BASE/api/changes" | j
    ;;
  conflict)
    seed
    cid="$(curl -s -X POST "$BASE/api/changes" -H 'Content-Type: application/json' \
      -d '{"actor":"甲","exit_cue":1,"return_cue":3,"duration_seconds":20}' \
      | pyjson "d['id']")"
    rev="$(ctx | revision_of)"
    echo ">> 取表版次 $rev 后，只把试穿时长从 20s 改为 35s"
    curl -s -X PATCH "$BASE/api/changes/$cid" -H 'Content-Type: application/json' \
      -d '{"duration_seconds":35}' >/dev/null
    echo ">> 用旧草稿（版次 $rev）插一条提示：应成功，且时长保持 35s"
    body="$(python3 - "$rev" <<'PY'
import json, sys
print(json.dumps({"revision": int(sys.argv[1]), "cues": [
    {"original_id": 1, "scheduled_second": 0,  "extra_cap": 20},
    {"original_id": None, "scheduled_second": 10, "extra_cap": 20},
    {"original_id": 2, "scheduled_second": 20, "extra_cap": 20},
    {"original_id": 3, "scheduled_second": 50, "extra_cap": 20},
]}, ensure_ascii=False))
PY
)"
    curl -s -X POST "$BASE/api/cues/revision" -H 'Content-Type: application/json' -d "$body" | j
    ;;
  *) echo "usage: $0 {overlap|update|stale|insert|reject|conflict} [BASE_URL]" >&2; exit 1;;
esac
