#!/usr/bin/env python3
"""End-to-end demo of bank receipt reconciliation and bank corrections.

Uses only the HTTP API (urllib, no third-party dependency).  Net amounts are
computed from the sample CSV purely to build valid requests; the service
recomputes every net amount itself from the currently serving detail rows.

Scenario:
  1. query each store-day's receivable net and current write-off state;
  2. submit bank batch BNK-20261130 rev 1: one transfer clears S001/S002/S003
     on 2026-11-30 through two receipts;
  3. a bad batch (amount off by one cent) is rejected as a whole, and the
     earlier effective reconciliation stays in place and queryable;
  4. the bank corrects BNK-20261130 with rev 2: S002 is released, S003 is
     reassigned to another receipt -- old revision becomes 'superseded';
  5. the released store-day can be claimed by another bank batch;
  6. migration publish + cleanup of an S001 serial range leaves the net amount
     unchanged, proving reconciliation uses the current serving detail.

Usage: python tools/demo_recon.py [base_url]
"""
from __future__ import annotations

import csv
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
BIZ = "2026-11-30"
SAMPLE = Path(__file__).resolve().parents[1] / "data" / "old_warehouse.csv"


def call(method: str, path: str, body=None, params=None):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def csv_nets() -> dict[tuple[str, str], int]:
    nets: dict[tuple[str, str], int] = defaultdict(int)
    with open(SAMPLE, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            if r["store_status"] == "closed":
                nets[(r["biz_date"], r["store_code"])] += int(r["amount_cents"])
    return dict(nets)


def show(title, status, body):
    print(f"\n== {title} -> HTTP {status}")
    print(json.dumps(body, ensure_ascii=False, indent=2))


def main() -> int:
    nets = csv_nets()
    n1, n2, n3 = nets[(BIZ, "S001")], nets[(BIZ, "S002")], nets[(BIZ, "S003")]

    print("== 1. receivable net and current write-off per store-day")
    for store in ("S001", "S002", "S003"):
        status, body = call("GET", f"/api/v1/reconciliation/store-days/{BIZ}/{store}")
        assert status == 200, body
        print(
            f"  {store}: net_cents={body['net_cents']} "
            f"written_off={body['written_off']} receipt={body['receipt_no']}"
        )
        assert body["net_cents"] == nets[(BIZ, store)]
        assert body["written_off"] is False

    print("\n== 2. submit BNK-20261130 rev 1 (two receipts, three store-days)")
    payload = {
        "bank_batch_no": "BNK-20261130",
        "revision": 1,
        "receipts": [
            {"receipt_no": "RCV-1001", "amount_cents": n1 + n2,
             "settlements": [
                 {"biz_date": BIZ, "store_code": "S001"},
                 {"biz_date": BIZ, "store_code": "S002"},
             ]},
            {"receipt_no": "RCV-1002", "amount_cents": n3,
             "settlements": [{"biz_date": BIZ, "store_code": "S003"}]},
        ],
    }
    status, body = call("POST", "/api/v1/reconciliation/receipt-batches", payload)
    show("rev 1 accepted", status, body)
    assert status == 201 and body["status"] == "effective"

    status, s1 = call("GET", f"/api/v1/reconciliation/store-days/{BIZ}/S001")
    assert s1["bank_batch_no"] == "BNK-20261130" and s1["receipt_no"] == "RCV-1001"
    print(f"  S001 now written off by {s1['receipt_no']} (rev {s1['revision']})")

    print("\n== 3. a bad batch is rejected as a whole; prior result survives")
    bad = {
        "bank_batch_no": "BNK-BAD",
        "revision": 1,
        "receipts": [
            # amount off by one cent
            {"receipt_no": "RCV-BAD", "amount_cents": n1 + 1,
             "settlements": [{"biz_date": BIZ, "store_code": "S001"}]},
        ],
    }
    status, body = call("POST", "/api/v1/reconciliation/receipt-batches", bad)
    show("bad batch rejected", status, body)
    assert status == 422 and body["error"]["code"] == "reconciliation_rejected"
    # The rejected batch is retained and queryable with its reasons.
    status, history = call("GET", "/api/v1/reconciliation/receipt-batches/BNK-BAD")
    assert status == 200 and history["status"] == "rejected"
    print(f"  rejected batch retained: {history['reject_reason']}")
    # Original link is untouched.
    _, s1b = call("GET", f"/api/v1/reconciliation/store-days/{BIZ}/S001")
    assert s1b["receipt_no"] == "RCV-1001", s1b
    print("  S001 still written off by RCV-1001 (prior reconciliation intact)")

    print("\n== 4. bank correction: BNK-20261130 rev 2 releases S002, reassigns S003")
    rev2 = {
        "bank_batch_no": "BNK-20261130",
        "revision": 2,
        "receipts": [
            {"receipt_no": "RCV-1001", "amount_cents": n1,
             "settlements": [{"biz_date": BIZ, "store_code": "S001"}]},
            {"receipt_no": "RCV-2002", "amount_cents": n3,
             "settlements": [{"biz_date": BIZ, "store_code": "S003"}]},
        ],
    }
    status, body = call("POST", "/api/v1/reconciliation/receipt-batches", rev2)
    show("rev 2 supersedes rev 1", status, body)
    assert status == 201 and body["status"] == "effective"

    status, old = call(
        "GET", "/api/v1/reconciliation/receipt-batches/BNK-20261130",
        params={"revision": 1},
    )
    assert old["status"] == "superseded"
    print("  rev 1 retained with status 'superseded'")

    expectations = {
        "S001": ("RCV-1001", True),
        "S002": (None, False),       # released
        "S003": ("RCV-2002", True),  # reassigned
    }
    for store, (receipt_no, written) in expectations.items():
        _, info = call("GET", f"/api/v1/reconciliation/store-days/{BIZ}/{store}")
        print(
            f"  {store}: written_off={info['written_off']} "
            f"receipt={info['receipt_no']} rev={info['revision']} net={info['net_cents']}"
        )
        assert info["written_off"] is written
        assert info["receipt_no"] == receipt_no

    print("\n== 5. released S002 can be claimed by another bank batch")
    other = {
        "bank_batch_no": "BNK-20261201",
        "revision": 1,
        "receipts": [
            {"receipt_no": "RCV-3001", "amount_cents": n2,
             "settlements": [{"biz_date": BIZ, "store_code": "S002"}]},
        ],
    }
    status, body = call("POST", "/api/v1/reconciliation/receipt-batches", other)
    assert status == 201, body
    print("  BNK-20261201 rev 1 effective for S002")

    print("\n== 6. migration publish + cleanup must not change the net amount")
    status, created = call(
        "POST",
        "/api/v1/migration/batches",
        {"biz_date": BIZ, "store_code": "S001", "seq_start": 1, "seq_end": 20},
    )
    assert status == 201 and created["state"] == "verified", created
    status, published = call(
        "POST", f"/api/v1/migration/batches/{created['id']}/publish"
    )
    assert status == 200, published
    status, cleaned = call("POST", "/api/v1/migration/cleanup", {"biz_date": BIZ})
    assert status == 200, cleaned
    _, info = call("GET", f"/api/v1/reconciliation/store-days/{BIZ}/S001")
    print(
        f"  after publish+cleanup: S001 net_cents={info['net_cents']} "
        f"(csv reference={n1}), still on {info['receipt_no']}"
    )
    assert info["net_cents"] == n1
    assert info["receipt_no"] == "RCV-1001"

    print("\n== 7. latest-revision overview")
    status, listing = call("GET", "/api/v1/reconciliation/receipt-batches")
    assert status == 200
    for item in listing["items"]:
        print(
            f"  {item['bank_batch_no']} rev {item['revision']}: {item['status']}"
        )

    print("\nOK: 核销、整批退回、换报（改派/解除）、跨批互斥、迁仓净额不变均验证通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
