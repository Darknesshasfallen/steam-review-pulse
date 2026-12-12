#!/bin/bash
# Run the migrated Actor on Apify with no proxy, then poll and report.
set -uo pipefail
API="https://api.apify.com/v2"
# Token lives only on the box (mode 600); never pass it on the command line.
if [ -z "${APIFY_TOKEN:-}" ] && [ -r "$HOME/.hermes/apify.env" ]; then
  set -a; . "$HOME/.hermes/apify.env"; set +a
fi
TOK="$APIFY_TOKEN"
ACT="mBCDWOTazyzJgB3fh"

RID=$(curl -sS -X POST "$API/acts/$ACT/runs" \
  -H "Authorization: Bearer $TOK" -H "Content-Type: application/json" \
  -d '{"appId":"1245620","maxReviews":150,"days":30,"language":"all","source":"auto","proxyConfiguration":{"useApifyProxy":false},"maxTotalChargeUsd":1.0}' \
  | python3 -c "import json,sys; d=json.load(sys.stdin); print(d.get('data',{}).get('id') or d)")
echo "RUN=$RID"

for i in $(seq 1 40); do
  S=$(curl -sS -H "Authorization: Bearer $TOK" "$API/actor-runs/$RID" | python3 -c "import json,sys; print(json.load(sys.stdin)['data']['status'])")
  case "$S" in SUCCEEDED|FAILED|ABORTED|TIMED-OUT) echo "STATUS=$S"; break;; esac
  sleep 8
done

curl -sS -H "Authorization: Bearer $TOK" "$API/actor-runs/$RID" > /home/hermes/.hermes/cache/scratch/run_final.json
python3 - <<'PY'
import json
d = json.load(open('/home/hermes/.hermes/cache/scratch/run_final.json'))['data']
print("status", d['status'], "usageUsd", d.get('usageTotalUsd'), "computeUnits", (d.get('usage') or {}).get('ACTOR_COMPUTE_UNITS'))
print("dataset", d['defaultDatasetId'], "kv", d['defaultKeyValueStoreId'], "started", d.get('startedAt'), "finished", d.get('finishedAt'))
print("exitCode", d.get('exitCode'))
PY
