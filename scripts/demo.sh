#!/usr/bin/env bash
# 手动实测脚本：
#   scripts/demo.sh overlap   $BASE_URL   —— 两次换装撞时，验证最小补时与不重叠起止秒
#   scripts/demo.sh update    $BASE_URL   —— 排程期间更新试穿时长，验证按新时长出结果
#   scripts/demo.sh stale     $BASE_URL   —— 结果发出后时长变化，验证 stale 与重排提示
set -euo pipefail

BASE="${2:-http://127.0.0.1:8000}"
j() { python3 -c "import sys,json;print(json.dumps(json.load(sys.stdin),ensure_ascii=False,indent=2))"; }
wait_job() {
  local id="$1"
  for _ in $(seq 1 100); do
    body="$(curl -s "$BASE/api/schedules/$id")"
    st="$(printf '%s' "$body" | python3 -c "import sys,json;print(json.load(sys.stdin)['status'])")"
    if [ "$st" != "pending" ] && [ "$st" != "running" ]; then printf '%s' "$body"; return 0; fi
    sleep 0.1
  done
  echo "job $id timed out" >&2; return 1
}

seed() {
  # clean slate for repeatable manual runs
  for id in $(curl -s "$BASE/api/changes" | python3 -c "import sys,json;print(' '.join(str(c['id']) for c in json.load(sys.stdin)))"); do
    curl -s -X DELETE "$BASE/api/changes/$id" >/dev/null
  done
  curl -s -X PUT "$BASE/api/cues" -H 'Content-Type: application/json' \
    -d '{"cues":[{"scheduled_second":0,"extra_cap":20},{"scheduled_second":20,"extra_cap":20},{"scheduled_second":50,"extra_cap":20}]}' >/dev/null
}

case "${1:-}" in
  overlap)
    seed
    curl -s -X POST "$BASE/api/changes" -H 'Content-Type: application/json' \
      -d '{"actor":"甲","exit_cue":1,"return_cue":3,"duration_seconds":30}' | j
    curl -s -X POST "$BASE/api/changes" -H 'Content-Type: application/json' \
      -d '{"actor":"乙","exit_cue":1,"return_cue":3,"duration_seconds":30}' | j
    jid="$(curl -s -X POST "$BASE/api/schedules" | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")"
    wait_job "$jid" | j
    ;;
  update)
    seed
    cid="$(curl -s -X POST "$BASE/api/changes" -H 'Content-Type: application/json' \
      -d '{"actor":"甲","exit_cue":1,"return_cue":3,"duration_seconds":40}' \
      | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")"
    jid="$(curl -s -X POST "$BASE/api/schedules" | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")"
    echo ">> 排程进行中，把试穿时长从 40s 改为 55s"
    curl -s -X PATCH "$BASE/api/changes/$cid" -H 'Content-Type: application/json' \
      -d '{"duration_seconds":55}' | j
    wait_job "$jid" | j
    ;;
  stale)
    seed
    cid="$(curl -s -X POST "$BASE/api/changes" -H 'Content-Type: application/json' \
      -d '{"actor":"甲","exit_cue":1,"return_cue":3,"duration_seconds":40}' \
      | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")"
    jid="$(curl -s -X POST "$BASE/api/schedules" | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")"
    wait_job "$jid" >/dev/null
    echo ">> 结果已发出，把试穿时长改为 55s"
    curl -s -X PATCH "$BASE/api/changes/$cid" -H 'Content-Type: application/json' \
      -d '{"duration_seconds":55}' >/dev/null
    curl -s "$BASE/api/schedules/$jid" | j
    echo ">> 重新排程"
    nid="$(curl -s -X POST "$BASE/api/schedules" | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")"
    wait_job "$nid" | j
    ;;
  *) echo "usage: $0 {overlap|update|stale} [BASE_URL]" >&2; exit 1;;
esac
