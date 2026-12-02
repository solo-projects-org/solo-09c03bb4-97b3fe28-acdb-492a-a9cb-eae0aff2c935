"""Bank receipt reconciliation: submit, reject, supersede, concurrency."""
from __future__ import annotations

import csv
import threading
from pathlib import Path

SAMPLE = Path(__file__).resolve().parents[1] / "data" / "old_warehouse.csv"
BIZ = "2026-11-30"
BIZ2 = "2026-12-01"


def _csv_nets() -> dict[tuple[str, str], int]:
    nets: dict[tuple[str, str], int] = {}
    with open(SAMPLE, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            if r["store_status"] != "closed":
                continue
            key = (r["biz_date"], r["store_code"])
            nets[key] = nets.get(key, 0) + int(r["amount_cents"])
    return nets


NETS = _csv_nets()


def day(store, biz=BIZ):
    return {"biz_date": biz, "store_code": store}


def submit(client, bank_batch_no, revision, receipts):
    return client.post(
        "/api/v1/reconciliation/receipt-batches",
        json={
            "bank_batch_no": bank_batch_no,
            "revision": revision,
            "receipts": receipts,
        },
    )


def receipt(no, amount, *days):
    return {"receipt_no": no, "amount_cents": amount, "settlements": list(days)}


def store_day(client, store, biz=BIZ):
    return client.get(f"/api/v1/reconciliation/store-days/{biz}/{store}")


def test_happy_path_one_receipt_clears_several_days(client):
    stores = ["S001", "S002", "S003"]
    total = sum(NETS[(BIZ, s)] for s in stores)
    resp = submit(
        client, "BANK-A", 1,
        [receipt("R-1", total, day("S001"), day("S002"), day("S003"))],
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "effective"
    assert body["revision"] == 1
    assert len(body["receipts"]) == 1
    assert body["receipts"][0]["net_sum_cents"] == total
    nets = {(s["biz_date"], s["store_code"]): s["net_cents"]
            for s in body["receipts"][0]["settlements"]}
    for s in stores:
        assert nets[(BIZ, s)] == NETS[(BIZ, s)]

    for s in stores:
        info = store_day(client, s).json()
        assert info["written_off"] is True
        assert info["net_cents"] == NETS[(BIZ, s)]
        assert info["bank_batch_no"] == "BANK-A"
        assert info["revision"] == 1
        assert info["receipt_no"] == "R-1"


def test_multiple_receipts_in_one_batch(client):
    r1 = NETS[(BIZ, "S001")]
    r2 = NETS[(BIZ, "S002")] + NETS[(BIZ, "S003")]
    resp = submit(
        client, "BANK-B", 1,
        [receipt("R-A", r1, day("S001")),
         receipt("R-B", r2, day("S002"), day("S003"))],
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["status"] == "effective"
    assert store_day(client, "S002").json()["receipt_no"] == "R-B"


def test_amount_mismatch_rejects_whole_batch_and_keeps_prior(client):
    good = NETS[(BIZ, "S001")]
    first = submit(client, "BANK-C", 1, [receipt("R-1", good, day("S001"))])
    assert first.status_code == 201

    # A second, bad batch: first receipt fine, second off by one cent.
    bad = submit(
        client, "BANK-D", 1,
        [
            receipt("R-2", good, day("S002")),
            receipt("R-3", NETS[(BIZ, "S003")] + 1, day("S003")),
        ],
    )
    assert bad.status_code == 422
    err = bad.json()["error"]
    assert err["code"] == "reconciliation_rejected"
    codes = {e["code"] for e in err["detail"]["errors"]}
    assert "amount_mismatch" in codes

    # Rejected batch is retained and queryable with reasons.
    history = client.get("/api/v1/reconciliation/receipt-batches/BANK-D").json()
    assert history["status"] == "rejected"
    assert history["reject_reason"]
    assert len(history["receipts"]) == 2  # full payload kept

    # Prior effective reconciliation untouched; S003 stays free.
    assert store_day(client, "S001").json()["receipt_no"] == "R-1"
    assert store_day(client, "S003").json()["written_off"] is False

    # The rejected revision shows up in the batch list.
    listing = client.get("/api/v1/reconciliation/receipt-batches").json()["items"]
    statuses = {b["bank_batch_no"]: b["status"] for b in listing}
    assert statuses == {"BANK-C": "effective", "BANK-D": "rejected"}


def test_open_store_day_rejected(client):
    resp = submit(
        client, "BANK-E", 1,
        [receipt("R-1", NETS[(BIZ, "S001")], day("S001")),
         receipt("R-2", 1, day("S004"))],
    )
    assert resp.status_code == 422
    codes = {e["code"] for e in resp.json()["error"]["detail"]["errors"]}
    assert "store_day_open" in codes
    # Nothing from this batch took effect.
    assert store_day(client, "S001").json()["written_off"] is False


def test_unknown_store_day_rejected(client):
    resp = submit(
        client, "BANK-F", 1,
        [receipt("R-1", 1, day("S999"))],
    )
    assert resp.status_code == 422
    codes = {e["code"] for e in resp.json()["error"]["detail"]["errors"]}
    assert "store_day_not_found" in codes


def test_store_day_can_only_be_written_off_once_across_batches(client):
    first = submit(
        client, "BANK-G", 1,
        [receipt("R-1", NETS[(BIZ, "S001")], day("S001"))],
    )
    assert first.status_code == 201

    second = submit(
        client, "BANK-H", 1,
        [receipt("R-9", NETS[(BIZ, "S001")], day("S001"))],
    )
    assert second.status_code == 422
    codes = {e["code"] for e in second.json()["error"]["detail"]["errors"]}
    assert "settlement_already_written_off" in codes
    # Original link survives.
    assert store_day(client, "S001").json()["bank_batch_no"] == "BANK-G"


def test_duplicate_store_day_within_one_batch_rejected(client):
    resp = submit(
        client, "BANK-I", 1,
        [receipt("R-1", NETS[(BIZ, "S001")] * 2,
                 day("S001"), day("S001"))],
    )
    assert resp.status_code == 422
    codes = {e["code"] for e in resp.json()["error"]["detail"]["errors"]}
    assert "duplicate_settlement_in_batch" in codes


def test_duplicate_store_day_across_receipts_rejected(client):
    resp = submit(
        client, "BANK-J", 1,
        [
            receipt("R-1", NETS[(BIZ, "S001")], day("S001")),
            receipt("R-2", NETS[(BIZ, "S001")], day("S001")),
        ],
    )
    assert resp.status_code == 422
    codes = {e["code"] for e in resp.json()["error"]["detail"]["errors"]}
    assert "duplicate_settlement_in_batch" in codes
    assert store_day(client, "S001").json()["written_off"] is False


def test_higher_revision_supersedes_and_can_release_and_reassign(client):
    # Revision 1: R-1 clears S001+S002, R-2 clears S003.
    rev1 = submit(
        client, "BANK-K", 1,
        [
            receipt("R-1", NETS[(BIZ, "S001")] + NETS[(BIZ, "S002")],
                    day("S001"), day("S002")),
            receipt("R-2", NETS[(BIZ, "S003")], day("S003")),
        ],
    )
    assert rev1.status_code == 201
    rev1_id = rev1.json()["id"]

    # Revision 2 (bank correction): R-1 now only clears S001 (S002 released),
    # and S003 is reassigned to R-3.
    rev2 = submit(
        client, "BANK-K", 2,
        [
            receipt("R-1", NETS[(BIZ, "S001")], day("S001")),
            receipt("R-3", NETS[(BIZ, "S003")], day("S003")),
        ],
    )
    assert rev2.status_code == 201, rev2.text
    assert rev2.json()["status"] == "effective"

    # Old revision is retained and marked superseded.
    old = client.get(
        "/api/v1/reconciliation/receipt-batches/BANK-K", params={"revision": 1}
    ).json()
    assert old["status"] == "superseded"
    assert old["id"] == rev1_id
    assert old["superseded_at"]

    # S002 released, S001 stays on R-1, S003 reassigned to R-3.
    s1 = store_day(client, "S001").json()
    s2 = store_day(client, "S002").json()
    s3 = store_day(client, "S003").json()
    assert s1["written_off"] and s1["receipt_no"] == "R-1" and s1["revision"] == 2
    assert s2["written_off"] is False and s2["bank_batch_no"] is None
    assert s3["written_off"] and s3["receipt_no"] == "R-3" and s3["revision"] == 2

    # Default (no revision) returns the latest one.
    latest = client.get("/api/v1/reconciliation/receipt-batches/BANK-K").json()
    assert latest["revision"] == 2 and latest["status"] == "effective"


def test_stale_revision_rejected(client):
    submit(client, "BANK-L", 2, [receipt("R-1", NETS[(BIZ, "S001")], day("S001"))])
    lower = submit(client, "BANK-L", 1,
                   [receipt("R-1", NETS[(BIZ, "S001")], day("S001"))])
    assert lower.status_code == 409
    assert lower.json()["error"]["code"] == "stale_revision"
    same = submit(client, "BANK-L", 2,
                  [receipt("R-1", NETS[(BIZ, "S001")], day("S001"))])
    assert same.status_code == 409
    assert same.json()["error"]["code"] == "revision_exists"


def test_rejected_revision_may_be_resubmitted_with_same_number(client):
    bad = submit(client, "BANK-M", 1,
                 [receipt("R-1", NETS[(BIZ, "S001")] + 1, day("S001"))])
    assert bad.status_code == 422
    good = submit(client, "BANK-M", 1,
                  [receipt("R-1", NETS[(BIZ, "S001")], day("S001"))])
    assert good.status_code == 201, good.text
    assert good.json()["status"] == "effective"
    # The rejected attempt remains in history under its own row id.
    rows = client.get("/api/v1/reconciliation/receipt-batches/BANK-M").json()
    assert rows["revision"] == 1 and rows["status"] == "effective"


def test_net_amount_follows_migration_and_cleanup(client):
    """Net computed from the current serving detail must equal the CSV total
    after a lakehouse range is published and the old copy cleaned."""
    before = store_day(client, "S001").json()["net_cents"]
    assert before == NETS[(BIZ, "S001")]

    created = client.post(
        "/api/v1/migration/batches",
        json={"biz_date": BIZ, "store_code": "S001", "seq_start": 1, "seq_end": 20},
    ).json()
    assert created["state"] == "verified"
    batch_id = created["id"]
    assert client.post(f"/api/v1/migration/batches/{batch_id}/publish").status_code == 200
    assert client.post(
        "/api/v1/migration/cleanup", json={"biz_date": BIZ}
    ).status_code == 200

    after = store_day(client, "S001").json()
    assert after["net_cents"] == NETS[(BIZ, "S001")] == before

    # Reconciliation still works against the migrated/cleaned store-day.
    resp = submit(client, "BANK-N", 1,
                  [receipt("R-1", after["net_cents"], day("S001"))])
    assert resp.status_code == 201, resp.text


def test_reconciliation_and_migration_interleave(client):
    """While reconciliation batches take effect, migration publish/cleanup and
    other reconciliation batches still succeed."""
    r1 = submit(client, "BANK-O", 1,
                [receipt("R-1", NETS[(BIZ, "S002")], day("S002"))])
    assert r1.status_code == 201

    created = client.post(
        "/api/v1/migration/batches",
        json={"biz_date": BIZ, "store_code": "S001", "seq_start": 1, "seq_end": 10},
    ).json()
    assert created["state"] == "verified"
    assert client.post(
        f"/api/v1/migration/batches/{created['id']}/publish"
    ).status_code == 200
    assert client.post(
        "/api/v1/migration/cleanup", json={"biz_date": BIZ}
    ).status_code == 200

    # Another bank batch can still take effect and sees the same net.
    r2 = submit(client, "BANK-P", 1,
                [receipt("R-2", NETS[(BIZ, "S001")], day("S001"))])
    assert r2.status_code == 201, r2.text
    assert store_day(client, "S001").json()["net_cents"] == NETS[(BIZ, "S001")]
    assert store_day(client, "S002").json()["bank_batch_no"] == "BANK-O"


def test_concurrent_conflicting_batches_only_one_wins(client):
    """Two batches claiming the same store-day race: the active-link PK makes
    exactly one win; the loser is rejected, nothing is partially applied."""
    results: list[dict] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def worker(bank):
        try:
            barrier.wait(timeout=10)
            resp = submit(
                client, bank, 1,
                [receipt(f"R-{bank}", NETS[(BIZ, "S001")], day("S001"))],
            )
            results.append({"bank": bank, "status": resp.status_code})
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=("BANK-X",))
    t2 = threading.Thread(target=worker, args=("BANK-Y",))
    t1.start(); t2.start()
    t1.join(timeout=20); t2.join(timeout=20)
    assert not t1.is_alive() and not t2.is_alive()
    assert not errors, errors
    assert sorted(r["status"] for r in results) == [201, 422]

    info = store_day(client, "S001").json()
    assert info["written_off"] is True
    assert info["bank_batch_no"] in ("BANK-X", "BANK-Y")


def test_store_day_query_404_and_open_day(client):
    assert client.get(
        f"/api/v1/reconciliation/store-days/{BIZ}/S999"
    ).status_code == 404
    open_day = client.get(f"/api/v1/reconciliation/store-days/{BIZ}/S004").json()
    assert open_day["store_day_status"] == "open"
    assert open_day["written_off"] is False
    assert open_day["net_cents"] == 0


def test_bad_payload_shapes(client):
    # Non-positive amount and empty receipts list.
    resp = client.post(
        "/api/v1/reconciliation/receipt-batches",
        json={"bank_batch_no": "BANK-Q", "revision": 1,
              "receipts": [receipt("R-1", 0, day("S001"))]},
    )
    assert resp.status_code == 422
    assert any(
        e["code"] == "bad_amount"
        for e in resp.json()["error"]["detail"]["errors"]
    )

    resp = client.post(
        "/api/v1/reconciliation/receipt-batches",
        json={"bank_batch_no": "BANK-Q", "revision": 1, "receipts": []},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["detail"]["errors"][0]["code"] == "empty_receipts"

    # Pydantic-level shape errors (missing fields / wrong types) -> 422 too.
    resp = client.post(
        "/api/v1/reconciliation/receipt-batches",
        json={"bank_batch_no": "BANK-Q", "receipts": []},
    )
    assert resp.status_code == 422


def test_superseded_batch_releases_links_available_to_other_bank(client):
    # BANK-R holds S001 then a correction (rev 2) releases it.
    submit(client, "BANK-R", 1,
           [receipt("R-1", NETS[(BIZ, "S001")], day("S001"))])
    submit(client, "BANK-R", 2,
           [receipt("R-2", NETS[(BIZ, "S002")], day("S002"))])
    assert store_day(client, "S001").json()["written_off"] is False
    # Another bank may now claim the released day.
    resp = submit(client, "BANK-S", 1,
                  [receipt("R-9", NETS[(BIZ, "S001")], day("S001"))])
    assert resp.status_code == 201, resp.text


def test_revision_two_crosses_business_days(client):
    total = NETS[(BIZ, "S001")] + NETS[(BIZ2, "S001")]
    resp = submit(
        client, "BANK-T", 1,
        [receipt("R-1", total, day("S001", BIZ), day("S001", BIZ2))],
    )
    assert resp.status_code == 201, resp.text
    assert store_day(client, "S001", BIZ2).json()["receipt_no"] == "R-1"
