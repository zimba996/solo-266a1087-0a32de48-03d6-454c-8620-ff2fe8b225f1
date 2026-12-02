#!/usr/bin/env bash
# End-to-end demo for the single-process buffer pool API.
#
# Assumes the service is reachable at ${BASE_URL} (default http://localhost:8000).
# Start it with:  docker compose up --build
#
# The demo walks through:
#   1. write -> read (revision vs flushed_revision) -> flush
#   2. slow disk: a flush in progress does not block a same-page rewrite,
#      and other cached pages keep working
#   3. failing disk: flush fails explicitly and page replacement (eviction
#      flush) fails with 503 while the victim's modification is preserved
#   4. recovery after a restart reads the last flushed revision only
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
ID="demo-$$"

need() { command -v "$1" >/dev/null 2>&1 || { echo "missing dependency: $1" >&2; exit 1; }; }
need curl
need jq
need date

req() { curl -sS -H 'Content-Type: application/json' "$@"; }
bar() { printf '\n=== %s ===\n' "$1"; }

bar "0. health"
req "$BASE_URL/health" | jq .

bar "1. write/read/flush: revision and flushed_revision"
P="p-$ID"
req -X PUT "$BASE_URL/pages/$P" -d '{"text":"revision-1"}' | jq .
echo "-- read before flush (dirty, flushed_revision=0):"
req "$BASE_URL/pages/$P" | jq '{revision, flushed_revision, dirty, text_utf8}'
echo "-- flush (only rev 1 is acknowledged as newly written):"
req -X POST "$BASE_URL/pages/$P/flush" | jq .
echo "-- flush again with nothing new (newly_flushed_revision=null):"
req -X POST "$BASE_URL/pages/$P/flush" | jq .
req -X PUT "$BASE_URL/pages/$P" -d '{"text":"revision-2"}' | jq .
echo "-- read after second write (revision=2, flushed_revision=1):"
req "$BASE_URL/pages/$P" | jq '{revision, flushed_revision, dirty, text_utf8}'

bar "2. SLOW DISK: same-page rewrite while flush is in progress"
req -X POST "$BASE_URL/admin/faults" -d '{"delay_seconds": 3}' | jq .
SLOW="slow-$ID"
req -X PUT "$BASE_URL/pages/$SLOW" -d '{"text":"slow-v1"}' >/dev/null
# Kick off a flush that will take ~3s, then immediately rewrite the same page.
req -X POST "$BASE_URL/pages/$SLOW/flush" >/tmp/flush-result.$$ &
FLUSH_PID=$!
sleep 1
echo "-- rewrite same page while flush still running (returns immediately):"
START=$(date +%s%N)
req -X PUT "$BASE_URL/pages/$SLOW" -d '{"text":"slow-v2"}' | jq .
END=$(date +%s%N)
echo "   rewrite returned in $(( (END - START) / 1000000 ))ms (flush itself takes ~3s)"
echo "-- another cached page remains readable meanwhile:"
req "$BASE_URL/pages/$P" | jq '{revision, flushed_revision, dirty}'
wait "$FLUSH_PID"
echo "-- flush response (acknowledges only rev 1; rev 2 still dirty):"
jq . /tmp/flush-result.$$
rm -f /tmp/flush-result.$$
req "$BASE_URL/pages/$SLOW" | jq '{revision, flushed_revision, dirty, text_utf8}'
req -X POST "$BASE_URL/admin/faults" -d '{"delay_seconds": 0}' >/dev/null

bar "3. FAILING DISK: flush failure + page replacement failure"
req -X POST "$BASE_URL/admin/faults" -d '{"fail": true}' | jq .
echo "-- direct flush of a dirty page fails with HTTP 507, stays dirty:"
req -o /tmp/err.$$ -w "HTTP %{http_code}\n" -X POST "$BASE_URL/pages/$SLOW/flush"
jq . /tmp/err.$$
req "$BASE_URL/pages/$SLOW" | jq '{revision, flushed_revision, dirty}'
echo "-- fill the cache (size comes from BP_MAX_CACHED_PAGES, default 3):"
CAP=$(req "$BASE_URL/stats" | jq .max_cached_pages)
# Make every cached page dirty so eviction always needs a real disk write.
for pid in $(req "$BASE_URL/stats" | jq -r '.cached_page_ids[]'); do
  req -X PUT "$BASE_URL/pages/$pid" -d '{"text":"forced-dirty"}' >/dev/null
done
for i in $(seq 1 "$CAP"); do
  req -X PUT "$BASE_URL/pages/fill-$ID-$i" -d "{\"text\":\"fill-$i\"}" >/dev/null
done
echo "-- next write requires eviction; eviction flush fails -> HTTP 503:"
req -o /tmp/err.$$ -w "HTTP %{http_code}\n" -X PUT "$BASE_URL/pages/overflow-$ID" -d '{"text":"x"}'
jq . /tmp/err.$$
rm -f /tmp/err.$$
echo "-- cache is unchanged (victim modification preserved):"
req "$BASE_URL/stats" | jq '{cached_pages, dirty_pages, cached_page_ids}'
echo "-- restore disk health; the previously blocked write now succeeds:"
req -X POST "$BASE_URL/admin/faults" -d '{"fail": false}' >/dev/null
req -X PUT "$BASE_URL/pages/overflow-$ID" -d '{"text":"x"}' | jq .
req "$BASE_URL/stats" | jq '{cached_pages, cached_page_ids}'

bar "4. RESTART recovery: only the last flushed revision comes back"
R="restart-$ID"
req -X PUT "$BASE_URL/pages/$R" -d '{"text":"v1"}' >/dev/null
req -X POST "$BASE_URL/pages/$R/flush" >/dev/null
req -X PUT "$BASE_URL/pages/$R" -d '{"text":"v2-flushed"}' >/dev/null
req -X POST "$BASE_URL/pages/$R/flush" >/dev/null
req -X PUT "$BASE_URL/pages/$R" -d '{"text":"v3-never-flushed"}' >/dev/null
echo "-- now restart the service, e.g.: docker compose restart bufferpool"
echo "-- then re-run:  curl -s $BASE_URL/pages/$R | jq"
echo "   expected: text_utf8=\"v2-flushed\", revision=2, flushed_revision=2"

bar "done"
