#!/usr/bin/env bash
# Race demo for the buffer-pool eviction fix (curl + jq).
#
# Scenario from the bug report: the cache is full, a new page PUT triggers
# LRU eviction of a victim, and at the same instant another PUT writes that
# victim. Before the fix the victim PUT could return a new revision that the
# subsequent eviction discarded, so a later read (and a restart over the same
# data volume) returned the old content. The fix fences the eviction claim
# against the write commit and flushes the victim's final revision first.
#
# Start the service first, exactly as the README describes:
#     docker compose up --build
# then:
#     bash demo_race.sh                 # against http://localhost:8000
#     BASE_URL=http://host:8000 bash demo_race.sh
#
# The script runs several real concurrent interleavings, checks the read-after
# PUT invariant, exercises the flush-failure path, and leaves a page prepared
# for the restart check printed at the end.
set -uo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
ID="race-$$"
ROUNDS="${ROUNDS:-8}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

need() { command -v "$1" >/dev/null 2>&1 || { echo "missing dependency: $1" >&2; exit 1; }; }
need curl
need jq

pass=0
fail=0
check() { # check <description> <0|1>
  if [[ "$2" == "1" ]]; then
    printf '  PASS: %s\n' "$1"; pass=$((pass+1))
  else
    printf '  FAIL: %s\n' "$1"; fail=$((fail+1))
  fi
}

req() { curl -sS -H 'Content-Type: application/json' "$@"; }

echo "=== race demo against $BASE_URL (id=$ID) ==="
req "$BASE_URL/health" | jq -c . || { echo "service unreachable"; exit 2; }
CAP="$(req "$BASE_URL/stats" | jq '.max_cached_pages')"
echo "cache capacity: $CAP pages"

# Widen eviction flush windows with a small injected disk delay.
req -X POST "$BASE_URL/admin/faults" -d '{"delay_seconds": 0.2, "fail": false}' >/dev/null

for r in $(seq 0 $((ROUNDS-1))); do
  V="rv-${ID}-${r}"
  T="tr-${ID}-${r}"
  PAYLOAD="WIN-${ID}-${r}-$RANDOM"

  # Victim: rev1 durable, then a dirty rev2 that eviction must flush.
  req -X PUT "$BASE_URL/pages/$V" -d '{"text":"base-'"$r"'"}' >/dev/null
  req -X POST "$BASE_URL/pages/$V/flush" >/dev/null
  req -X PUT "$BASE_URL/pages/$V" -d '{"text":"dirty-base-'"$r"'"}' >/dev/null

  # Fire the capacity-trigger PUT and the victim PUT simultaneously.
  ( curl -sS -o "$WORK/t-$r.json" -w '%{http_code}' \
      -X PUT "$BASE_URL/pages/$T" -H 'Content-Type: application/json' \
      -d '{"text":"trigger-'"$r"'"}' > "$WORK/t-$r.code" ) &
  ( curl -sS -o "$WORK/v-$r.json" -w '%{http_code}' \
      -X PUT "$BASE_URL/pages/$V" -H 'Content-Type: application/json' \
      -d '{"text":"'"$PAYLOAD"'"}' > "$WORK/v-$r.code" ) &
  wait

  T_CODE="$(cat "$WORK/t-$r.code")"
  V_CODE="$(cat "$WORK/v-$r.code")"
  V_REV="$(jq -r '.revision // empty' "$WORK/v-$r.json")"
  GET_JSON="$(req "$BASE_URL/pages/$V")"
  GET_REV="$(printf '%s' "$GET_JSON" | jq -r '.revision')"
  GET_TEXT="$(printf '%s' "$GET_JSON" | jq -r '.text_utf8')"

  echo "--- round $r: trigger HTTP $T_CODE; victim PUT HTTP $V_CODE rev=$V_REV"
  check "both PUTs succeed on healthy disk (t=$T_CODE v=$V_CODE)" \
    "$([ "$T_CODE" = 200 ] && [ "$V_CODE" = 200 ] && echo 1 || echo 0)"
  check "read returns the PUT revision ($V_REV == $GET_REV)" \
    "$([ "$V_REV" = "$GET_REV" ] && echo 1 || echo 0)"
  check "read returns the PUT content" \
    "$([ "$GET_TEXT" = "$PAYLOAD" ] && echo 1 || echo 0)"
done

req -X POST "$BASE_URL/admin/faults" -d '{"delay_seconds": 0}' >/dev/null

echo
echo "=== flush failure during the interleaving ==="
FV="fv-${ID}"
OV="ov-${ID}"
FPAY="FAIL-VICTIM-WIN-${ID}"
req -X PUT "$BASE_URL/pages/$FV" -d '{"text":"fail-base"}' >/dev/null
req -X POST "$BASE_URL/pages/$FV/flush" >/dev/null
req -X PUT "$BASE_URL/pages/$FV" -d '{"text":"fail-dirty"}' >/dev/null

req -X POST "$BASE_URL/admin/faults" -d '{"fail": true}' >/dev/null
# Make every cached page dirty so replacement really attempts a disk write.
for pid in $(req "$BASE_URL/stats" | jq -r '.cached_page_ids[]'); do
  req -X PUT "$BASE_URL/pages/$pid" -d '{"text":"forced-dirty"}' >/dev/null
done

( curl -sS -o "$WORK/ov.json" -w '%{http_code}' \
    -X PUT "$BASE_URL/pages/$OV" -H 'Content-Type: application/json' \
    -d '{"text":"overflow"}' > "$WORK/ov.code" ) &
( curl -sS -o "$WORK/fv.json" -w '%{http_code}' \
    -X PUT "$BASE_URL/pages/$FV" -H 'Content-Type: application/json' \
    -d '{"text":"'"$FPAY"'"}' > "$WORK/fv.code" ) &
wait

OV_CODE="$(cat "$WORK/ov.code")"; FV_CODE="$(cat "$WORK/fv.code")"
OV_DETAIL="$(jq -r '.detail // empty' "$WORK/ov.json")"
FV_REV="$(jq -r '.revision // empty' "$WORK/fv.json")"
FV_GET="$(req "$BASE_URL/pages/$FV" | jq -c '{revision, text_utf8, dirty}')"
STATS="$(req "$BASE_URL/stats" | jq -c '{cached_pages, cached_page_ids}')"

echo "overflow PUT -> HTTP $OV_CODE: $OV_DETAIL"
echo "victim PUT   -> HTTP $FV_CODE, response: $(cat "$WORK/fv.json" | jq -c .)"
echo "victim read  -> $FV_GET"
echo "stats        -> $STATS"
check "capacity request reports 503 replacement failure" "$([ "$OV_CODE" = 503 ] && echo 1 || echo 0)"
check "503 detail names the replacement/flush failure" \
  "$(printf '%s' "$OV_DETAIL" | grep -q 'replacement failed' && echo 1 || echo 0)"
check "concurrent victim PUT still succeeds (HTTP $FV_CODE)" "$([ "$FV_CODE" = 200 ] && echo 1 || echo 0)"
check "failed eviction preserved the victim update" \
  "$(printf '%s' "$FV_GET" | jq -e --arg p "$FPAY" --arg r "$FV_REV" \
      '.text_utf8 == $p and .revision == ($r|tonumber)' >/dev/null && echo 1 || echo 0)"
check "cache still holds exactly $CAP pages including the victim" \
  "$(printf '%s' "$STATS" | jq -e --arg fv "$FV" --argjson cap "$CAP" \
      '.cached_pages == $cap and (.cached_page_ids | index($fv)) != null' >/dev/null && echo 1 || echo 0)"

echo
echo "=== disk recovery ==="
req -X POST "$BASE_URL/admin/faults" -d '{"fail": false}' >/dev/null
RC="$(curl -sS -o "$WORK/retry.json" -w '%{http_code}' \
  -X PUT "$BASE_URL/pages/$OV" -H 'Content-Type: application/json' -d '{"text":"overflow-retry"}')"
echo "retry overflow PUT -> HTTP $RC"
check "replacement succeeds after disk recovery" "$([ "$RC" = 200 ] && echo 1 || echo 0)"
req -X POST "$BASE_URL/pages/$FV/flush" >/dev/null

echo
echo "=== restart durability check (same data volume) ==="
RP="restart-race-${ID}"
req -X PUT "$BASE_URL/pages/$RP" -d '{"text":"restart-v1"}' >/dev/null
req -X POST "$BASE_URL/pages/$RP/flush" >/dev/null
req -X PUT "$BASE_URL/pages/$RP" -d '{"text":"restart-RACE-VERSION"}' >/dev/null
req -X POST "$BASE_URL/pages/$RP/flush" >/dev/null
echo "prepared page $RP with text='restart-RACE-VERSION' (revision 2, flushed)"
cat <<EOF
Now restart the service while keeping the Compose volume:
    docker compose restart bufferpool
Then verify the raced/flushed revision is read back from the original volume:
    curl -s $BASE_URL/pages/$RP | jq '{revision, flushed_revision, text_utf8}'
Expected: {"revision":2,"flushed_revision":2,"text_utf8":"restart-RACE-VERSION", ...}
EOF

echo
echo "=== summary: $pass checks passed, $fail failed ==="
[[ "$fail" -eq 0 ]]
