#!/usr/bin/env bash
# Bank receipt reconciliation example requests (curl).
# Net amounts are read from the running service's store-day query, so the
# script works regardless of which warehouse currently serves the detail rows.
# Requires curl + python3 (JSON plumbing only; no jq dependency).
set -euo pipefail
BASE="${1:-http://127.0.0.1:8000}"
BIZ="${BIZ:-2026-11-30}"

net() { # net <store_code> -> net_cents from the service
  curl -s "$BASE/api/v1/reconciliation/store-days/$BIZ/$1" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["net_cents"])'
}

N1=$(net S001); N2=$(net S002); N3=$(net S003)
echo "net amounts from service: S001=$N1 S002=$N2 S003=$N3"

echo "== 1. submit bank batch BNK-20261130 rev 1: two receipts clear three days"
python3 - "$N1" "$N2" "$N3" "$BIZ" > /tmp/recon_rev1.json <<'PY'
import json, sys
n1, n2, n3 = map(int, sys.argv[1:4])
biz = sys.argv[4]
payload = {
    "bank_batch_no": "BNK-20261130",
    "revision": 1,
    "receipts": [
        {"receipt_no": "RCV-1001", "amount_cents": n1 + n2,
         "settlements": [{"biz_date": biz, "store_code": "S001"},
                         {"biz_date": biz, "store_code": "S002"}]},
        {"receipt_no": "RCV-1002", "amount_cents": n3,
         "settlements": [{"biz_date": biz, "store_code": "S003"}]},
    ],
}
print(json.dumps(payload, ensure_ascii=False))
PY
curl -s -X POST "$BASE/api/v1/reconciliation/receipt-batches" \
  -H 'Content-Type: application/json' -d @/tmp/recon_rev1.json; echo

echo "== 2. query a store-day: receivable net + current write-off receipt"
curl -s "$BASE/api/v1/reconciliation/store-days/$BIZ/S001"; echo

echo "== 3. a bad batch (one cent off) is rejected as a whole; prior result survives"
python3 - "$N1" "$BIZ" > /tmp/recon_bad.json <<'PY'
import json, sys
n1, biz = int(sys.argv[1]), sys.argv[2]
print(json.dumps({
    "bank_batch_no": "BNK-BAD",
    "revision": 1,
    "receipts": [
        {"receipt_no": "RCV-BAD", "amount_cents": n1 + 1,
         "settlements": [{"biz_date": biz, "store_code": "S001"}]},
    ],
}))
PY
curl -s -X POST "$BASE/api/v1/reconciliation/receipt-batches" \
  -H 'Content-Type: application/json' -d @/tmp/recon_bad.json; echo
echo "   rejected batch remains queryable:"
curl -s "$BASE/api/v1/reconciliation/receipt-batches/BNK-BAD"; echo

echo "== 4. bank correction: rev 2 releases S002 and reassigns S003 to RCV-2002"
python3 - "$N1" "$N3" "$BIZ" > /tmp/recon_rev2.json <<'PY'
import json, sys
n1, n3, biz = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
print(json.dumps({
    "bank_batch_no": "BNK-20261130",
    "revision": 2,
    "receipts": [
        {"receipt_no": "RCV-1001", "amount_cents": n1,
         "settlements": [{"biz_date": biz, "store_code": "S001"}]},
        {"receipt_no": "RCV-2002", "amount_cents": n3,
         "settlements": [{"biz_date": biz, "store_code": "S003"}]},
    ],
}))
PY
curl -s -X POST "$BASE/api/v1/reconciliation/receipt-batches" \
  -H 'Content-Type: application/json' -d @/tmp/recon_rev2.json; echo

echo "== 5. old revision retained as superseded; S002 now released"
curl -s "$BASE/api/v1/reconciliation/receipt-batches/BNK-20261130?revision=1"; echo
curl -s "$BASE/api/v1/reconciliation/store-days/$BIZ/S002"; echo

echo "== 6. another bank batch claims the released S002"
python3 - "$N2" "$BIZ" > /tmp/recon_other.json <<'PY'
import json, sys
n2, biz = int(sys.argv[1]), sys.argv[2]
print(json.dumps({
    "bank_batch_no": "BNK-20261201",
    "revision": 1,
    "receipts": [
        {"receipt_no": "RCV-3001", "amount_cents": n2,
         "settlements": [{"biz_date": biz, "store_code": "S002"}]},
    ],
}))
PY
curl -s -X POST "$BASE/api/v1/reconciliation/receipt-batches" \
  -H 'Content-Type: application/json' -d @/tmp/recon_other.json; echo

echo "== 7. overview: latest revision of every bank batch"
curl -s "$BASE/api/v1/reconciliation/receipt-batches"; echo
