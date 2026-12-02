"""Bank receipt reconciliation rules.

A single bank transfer can clear several stores' daily settlements across
several business days.  The bank delivers receipts in *batches* keyed by
``(bank_batch_no, revision)``.  A batch only takes effect when **every**
receipt in it passes all checks (all-or-nothing); otherwise the whole batch is
recorded as ``rejected`` with the reasons and the previously effective
reconciliation is left untouched and queryable.

Invariants
----------
1. Every store-day named on a receipt must exist and be ``closed``.
2. A store-day's net amount is computed from the **currently serving detail
   rows** -- the same union rule as the paging API: old-warehouse rows not
   shadowed by an active lake batch, plus rows of active (``published`` /
   ``cleaned``) lake batches.  Migration publish/cleanup therefore never
   changes the net, only where the rows live.
3. For each receipt, the sum of the named store-days' net amounts must equal
   the receipt's credited amount (integer cents).
4. A store-day may appear at most once across all effective receipts.  The
   ``receipt_active_links`` primary key enforces this at the storage layer;
   the service check produces a readable error first.
5. A correction is a full re-report with a strictly higher revision number.
   It atomically supersedes the previous effective revision, which may
   reassign or release the store-days the old revision held.

Reads (paging) never take the write lock; migration and reconciliation only
serialise their short write transactions, so other batches can still take
effect and migration publish/cleanup can still run while one batch is being
checked.
"""
from __future__ import annotations

import sqlite3
from typing import Any

from .db import read_tx, write_tx
from .models import (
    ReceiptBatchOut,
    ReceiptBatchRequest,
    ReceiptIn,
    ReceiptOut,
    SettlementOut,
    StoreDayReconciliationOut,
)
from .service import ApiError, _now, _store_day_status, _validate_date, _validate_store

# Same union as the paging SQL, aggregated for one store-day.  Old rows behind
# an active lake batch are excluded; active lake rows are included.  Both
# branches require the store-day to be closed.
_NET_SQL = """
SELECT COALESCE(SUM(amount_cents), 0) AS net_cents FROM (
    SELECT o.amount_cents
    FROM ledger_old AS o
    JOIN store_days AS sd
      ON sd.biz_date = o.biz_date AND sd.store_code = o.store_code
     AND sd.status = 'closed'
    WHERE o.biz_date = ? AND o.store_code = ?
      AND NOT EXISTS (
          SELECT 1 FROM batches AS b
          WHERE b.biz_date = o.biz_date AND b.store_code = o.store_code
            AND b.state IN ('published', 'cleaned')
            AND o.seq_no BETWEEN b.start_seq AND b.end_seq
      )
    UNION ALL
    SELECT l.amount_cents
    FROM ledger_lake AS l
    JOIN batches AS b ON b.id = l.batch_id AND b.state IN ('published', 'cleaned')
    JOIN store_days AS sd
      ON sd.biz_date = l.biz_date AND sd.store_code = l.store_code
     AND sd.status = 'closed'
    WHERE l.biz_date = ? AND l.store_code = ?
)
"""


def serving_net_cents(
    conn: sqlite3.Connection, biz_date: str, store_code: str
) -> int:
    """Net amount of one closed store-day from the currently serving rows."""
    row = conn.execute(_NET_SQL, (biz_date, store_code, biz_date, store_code)).fetchone()
    return int(row["net_cents"])


# ---------------------------------------------------------------------------
# Submission
# ---------------------------------------------------------------------------


def _latest_revision(
    conn: sqlite3.Connection, bank_batch_no: str
) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT * FROM receipt_batches
        WHERE bank_batch_no = ?
        ORDER BY revision DESC
        LIMIT 1
        """,
        (bank_batch_no,),
    ).fetchone()


def _persist_batch(
    conn: sqlite3.Connection,
    req: ReceiptBatchRequest,
    status: str,
    nets: dict[tuple[str, str], int],
    reject_reason: str | None,
    now: str,
) -> int:
    """Insert the submitted revision (always retained, even when rejected)."""
    cur = conn.execute(
        """
        INSERT INTO receipt_batches
            (bank_batch_no, revision, status, reject_reason, created_at,
             effective_at, superseded_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            req.bank_batch_no,
            req.revision,
            status,
            reject_reason,
            now,
            now if status == "effective" else None,
            None,
        ),
    )
    batch_id = int(cur.lastrowid)
    for receipt in req.receipts:
        keys = [(s.biz_date, s.store_code) for s in receipt.settlements]
        net_sum = sum(nets[k] for k in keys) if all(k in nets for k in keys) else None
        rcur = conn.execute(
            """
            INSERT INTO receipts (batch_id, receipt_no, amount_cents, net_sum_cents)
            VALUES (?, ?, ?, ?)
            """,
            (batch_id, receipt.receipt_no, receipt.amount_cents, net_sum),
        )
        receipt_id = int(rcur.lastrowid)
        conn.executemany(
            """
            INSERT INTO receipt_settlements
                (receipt_id, batch_id, biz_date, store_code, net_cents)
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                (
                    receipt_id,
                    batch_id,
                    s.biz_date,
                    s.store_code,
                    nets.get((s.biz_date, s.store_code)),
                )
                for s in receipt.settlements
            ],
        )
    return batch_id


def submit_receipt_batch(
    conn: sqlite3.Connection, req: ReceiptBatchRequest
) -> ReceiptBatchOut:
    """Validate and apply one bank receipt batch revision atomically.

    On any rule violation the whole batch is persisted as ``rejected`` (with
    the reasons) and an :class:`ApiError` 422 is raised *after commit*, so the
    prior effective reconciliation survives and remains queryable.
    """
    # Normalise whitespace once; every check, persisted row and active link
    # then uses the same canonical strings.
    bank_batch_no = (req.bank_batch_no or "").strip()
    if not bank_batch_no:
        raise ApiError(422, "bad_bank_batch", "bank_batch_no 不能为空")
    req = ReceiptBatchRequest(
        bank_batch_no=bank_batch_no,
        revision=req.revision,
        receipts=[
            ReceiptIn(
                receipt_no=(r.receipt_no or "").strip(),
                amount_cents=r.amount_cents,
                settlements=r.settlements,
            )
            for r in req.receipts
        ],
    )

    errors: list[dict[str, Any]] = []

    # BEGIN IMMEDIATE gives a single serialised write transaction: the net
    # amounts, the active-link conflict checks and the swap share one snapshot.
    conn.execute("BEGIN IMMEDIATE")
    committed = False
    try:
        latest = _latest_revision(conn, bank_batch_no)
        if latest is not None:
            if latest["status"] in ("effective", "superseded"):
                if req.revision < latest["revision"]:
                    raise ApiError(
                        409,
                        "stale_revision",
                        f"修订号 {req.revision} 低于已生效修订号 {latest['revision']}，"
                        "银行更正必须使用更高修订号",
                    )
                if req.revision == latest["revision"]:
                    raise ApiError(
                        409,
                        "revision_exists",
                        f"银行批号 {bank_batch_no} 修订号 {req.revision} 已生效，"
                        "不能重复报送；更正请使用更高修订号",
                    )
            elif req.revision > latest["revision"]:
                # A rejected revision may be re-sent with the same number, but a
                # higher number is of course also a new submission.
                pass

        if not req.receipts:
            errors.append({"code": "empty_receipts", "message": "批次内没有任何回单"})

        # ---- structural checks (no snapshot dependency) -----------------
        receipt_nos: set[str] = set()
        # (receipt_no, biz_date, store_code) pairs, for duplicate detection.
        batch_pairs: set[tuple[str, str, str]] = set()
        for receipt in req.receipts:
            rno = (receipt.receipt_no or "").strip()
            if not rno:
                errors.append({"code": "empty_receipt_no", "message": "存在回单号为空的回单"})
            elif rno in receipt_nos:
                errors.append(
                    {"code": "duplicate_receipt_no", "message": f"批次内回单号重复: {rno}"}
                )
            else:
                receipt_nos.add(rno)
            if receipt.amount_cents <= 0:
                errors.append(
                    {
                        "code": "bad_amount",
                        "message": f"回单 {rno or '?'} 到账金额必须为正整数分",
                        "receipt_no": rno or None,
                    }
                )
            if not receipt.settlements:
                errors.append(
                    {
                        "code": "empty_settlements",
                        "message": f"回单 {rno or '?'} 没有列出所结清的日结",
                        "receipt_no": rno or None,
                    }
                )
            for ref in receipt.settlements:
                try:
                    biz_date = _validate_date(ref.biz_date)
                except ApiError as exc:
                    errors.append(
                        {
                            "code": exc.code,
                            "message": exc.message,
                            "receipt_no": rno or None,
                        }
                    )
                    continue
                try:
                    store_code = _validate_store(ref.store_code)
                except ApiError as exc:
                    errors.append(
                        {
                            "code": exc.code,
                            "message": exc.message,
                            "receipt_no": rno or None,
                        }
                    )
                    continue
                key = (rno, biz_date, store_code)
                if key in batch_pairs:
                    errors.append(
                        {
                            "code": "duplicate_settlement_in_batch",
                            "message": (
                                f"日结 {biz_date}/{store_code} 在本批回单 {rno} 中重复出现"
                            ),
                            "receipt_no": rno,
                            "biz_date": biz_date,
                            "store_code": store_code,
                        }
                    )
                batch_pairs.add(key)

        # ---- snapshot checks ---------------------------------------------
        # Unique store-days named anywhere in this batch.
        named_days: dict[tuple[str, str], None] = {}
        for receipt in req.receipts:
            for ref in receipt.settlements:
                try:
                    d = _validate_date(ref.biz_date)
                    s = _validate_store(ref.store_code)
                except ApiError:
                    continue
                named_days.setdefault((d, s), None)

        # A store-day listed by two different receipts inside this batch is
        # also a duplicate occurrence (same-receipt dupes reported above).
        for (d, s), _ in named_days.items():
            holders = sorted(
                {r for (r, dd, ss) in batch_pairs if dd == d and ss == s}
            )
            if len(holders) > 1:
                errors.append(
                    {
                        "code": "duplicate_settlement_in_batch",
                        "message": (
                            f"日结 {d}/{s} 在本批多张回单中出现: {', '.join(holders)}"
                        ),
                        "biz_date": d,
                        "store_code": s,
                        "receipt_nos": holders,
                    }
                )

        nets: dict[tuple[str, str], int] = {}
        for (d, s), _ in named_days.items():
            status = _store_day_status(conn, d, s)
            if status is None:
                errors.append(
                    {
                        "code": "store_day_not_found",
                        "message": f"门店日结不存在: {d}/{s}",
                        "biz_date": d,
                        "store_code": s,
                    }
                )
                continue
            if status != "closed":
                errors.append(
                    {
                        "code": "store_day_open",
                        "message": f"门店日结未关账，不能核销: {d}/{s}",
                        "biz_date": d,
                        "store_code": s,
                    }
                )
                continue
            nets[(d, s)] = serving_net_cents(conn, d, s)
            if nets[(d, s)] <= 0:
                errors.append(
                    {
                        "code": "empty_settlement",
                        "message": f"日结 {d}/{s} 当前供数明细净额为 0，无可核销金额",
                        "biz_date": d,
                        "store_code": s,
                        "net_cents": 0,
                    }
                )

        # Conflict with store-days already held by another effective batch.
        # The same bank batch's own active links are removed during the swap.
        for (d, s), _ in named_days.items():
            link = conn.execute(
                "SELECT * FROM receipt_active_links WHERE biz_date = ? AND store_code = ?",
                (d, s),
            ).fetchone()
            if link is not None and link["bank_batch_no"] != bank_batch_no:
                errors.append(
                    {
                        "code": "settlement_already_written_off",
                        "message": (
                            f"日结 {d}/{s} 已在生效回单 {link['receipt_no']} 中核销"
                            f"（银行批号 {link['bank_batch_no']}）"
                        ),
                        "biz_date": d,
                        "store_code": s,
                        "bank_batch_no": link["bank_batch_no"],
                        "receipt_no": link["receipt_no"],
                    }
                )

        # Per-receipt net sum vs credited amount.
        for receipt in req.receipts:
            rno = (receipt.receipt_no or "").strip() or "?"
            refs = []
            for ref in receipt.settlements:
                try:
                    d = _validate_date(ref.biz_date)
                    s = _validate_store(ref.store_code)
                except ApiError:
                    continue
                refs.append((d, s))
            if any(key not in nets for key in refs):
                # Net unavailable (missing/open day): the structural errors
                # above already explain it; skip the sum check.
                continue
            net_sum = sum(nets[key] for key in refs)
            if net_sum != receipt.amount_cents:
                errors.append(
                    {
                        "code": "amount_mismatch",
                        "message": (
                            f"回单 {rno} 到账金额 {receipt.amount_cents} 与所列日结净额之和 "
                            f"{net_sum} 不一致"
                        ),
                        "receipt_no": rno,
                        "amount_cents": receipt.amount_cents,
                        "net_sum_cents": net_sum,
                    }
                )

        now = _now()
        if errors:
            reason = f"整批退回：{len(errors)} 项校验不符"
            _persist_batch(conn, req, "rejected", nets, reason, now)
            conn.execute("COMMIT")
            committed = True
            raise ApiError(
                422,
                "reconciliation_rejected",
                "整批回单校验不符，已整批退回；原有核销结果不变",
                detail={"errors": errors},
            )

        # ---- all checks passed: swap atomically --------------------------
        prior = _latest_revision(conn, bank_batch_no)
        prior_effective_id = prior["id"] if prior and prior["status"] == "effective" else None
        if prior_effective_id is not None:
            # Release everything the old revision of THIS bank batch held.
            conn.execute(
                "DELETE FROM receipt_active_links WHERE bank_batch_no = ?",
                (bank_batch_no,),
            )
            conn.execute(
                "UPDATE receipt_batches SET status = 'superseded', superseded_at = ? WHERE id = ?",
                (now, prior_effective_id),
            )

        batch_id = _persist_batch(conn, req, "effective", nets, None, now)
        link_rows: list[tuple[Any, ...]] = []
        for receipt, rrow in zip(
            req.receipts,
            conn.execute(
                "SELECT id, receipt_no FROM receipts WHERE batch_id = ? ORDER BY id",
                (batch_id,),
            ).fetchall(),
        ):
            for ref in receipt.settlements:
                d = _validate_date(ref.biz_date)
                s = _validate_store(ref.store_code)
                link_rows.append(
                    (
                        d,
                        s,
                        batch_id,
                        rrow["id"],
                        rrow["receipt_no"],
                        bank_batch_no,
                        nets[(d, s)],
                        now,
                    )
                )
        # The PK here is the final guarantee that a store-day is held once.
        try:
            conn.executemany(
                """
                INSERT INTO receipt_active_links
                    (biz_date, store_code, batch_id, receipt_id, receipt_no,
                     bank_batch_no, net_cents, linked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                link_rows,
            )
        except sqlite3.IntegrityError as exc:
            # Defence in depth for a racing batch that passed the check above
            # but committed first: roll the whole batch back, nothing applies.
            raise ApiError(
                409,
                "settlement_already_written_off",
                "并发冲突：部分日结已被其他生效批次核销，整批未生效",
            ) from exc
        out = _load_batch_out(conn, batch_id)
        conn.execute("COMMIT")
        committed = True
        return out
    except ApiError:
        raise
    finally:
        if not committed:
            conn.execute("ROLLBACK")


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


def _load_batch_out(conn: sqlite3.Connection, batch_id: int) -> ReceiptBatchOut:
    batch = conn.execute(
        "SELECT * FROM receipt_batches WHERE id = ?", (batch_id,)
    ).fetchone()
    if batch is None:
        raise ApiError(404, "receipt_batch_not_found", f"回单批次不存在: {batch_id}")
    receipts = conn.execute(
        "SELECT * FROM receipts WHERE batch_id = ? ORDER BY id", (batch_id,)
    ).fetchall()
    receipt_outs: list[ReceiptOut] = []
    for r in receipts:
        settlements = conn.execute(
            """
            SELECT biz_date, store_code, net_cents
            FROM receipt_settlements WHERE receipt_id = ?
            ORDER BY biz_date, store_code
            """,
            (r["id"],),
        ).fetchall()
        receipt_outs.append(
            ReceiptOut(
                id=r["id"],
                receipt_no=r["receipt_no"],
                amount_cents=r["amount_cents"],
                net_sum_cents=r["net_sum_cents"],
                settlements=[
                    SettlementOut(
                        biz_date=row["biz_date"],
                        store_code=row["store_code"],
                        net_cents=row["net_cents"],
                    )
                    for row in settlements
                ],
            )
        )
    return ReceiptBatchOut(
        id=batch["id"],
        bank_batch_no=batch["bank_batch_no"],
        revision=batch["revision"],
        status=batch["status"],
        reject_reason=batch["reject_reason"],
        created_at=batch["created_at"],
        effective_at=batch["effective_at"],
        superseded_at=batch["superseded_at"],
        receipts=receipt_outs,
    )


def get_receipt_batch(
    conn: sqlite3.Connection, bank_batch_no: str, revision: int | None
) -> ReceiptBatchOut:
    bank_batch_no = _validate_store(bank_batch_no)
    with read_tx(conn):
        if revision is None:
            row = _latest_revision(conn, bank_batch_no)
            if row is None:
                raise ApiError(
                    404,
                    "receipt_batch_not_found",
                    f"银行批号不存在: {bank_batch_no}",
                )
            return _load_batch_out(conn, row["id"])
        row = conn.execute(
            "SELECT id FROM receipt_batches WHERE bank_batch_no = ? AND revision = ?",
            (bank_batch_no, revision),
        ).fetchone()
        if row is None:
            raise ApiError(
                404,
                "receipt_batch_not_found",
                f"回单批次不存在: {bank_batch_no} 修订号 {revision}",
            )
        return _load_batch_out(conn, row["id"])


def list_receipt_batches(conn: sqlite3.Connection) -> list[ReceiptBatchOut]:
    """Latest revision of every bank batch, oldest bank batch first."""
    with read_tx(conn):
        rows = conn.execute(
            """
            SELECT rb.* FROM receipt_batches AS rb
            JOIN (
                SELECT bank_batch_no, MAX(revision) AS revision
                FROM receipt_batches GROUP BY bank_batch_no
            ) AS latest
              ON latest.bank_batch_no = rb.bank_batch_no
             AND latest.revision = rb.revision
            ORDER BY rb.bank_batch_no
            """
        ).fetchall()
        return [_load_batch_out(conn, row["id"]) for row in rows]


def get_store_day_reconciliation(
    conn: sqlite3.Connection, biz_date: str, store_code: str
) -> StoreDayReconciliationOut:
    """Receivable net amount and the currently effective receipt for a day."""
    biz_date = _validate_date(biz_date)
    store_code = _validate_store(store_code)
    with read_tx(conn):
        status = _store_day_status(conn, biz_date, store_code)
        if status is None:
            raise ApiError(
                404,
                "store_day_not_found",
                f"门店日结不存在: {biz_date}/{store_code}",
            )
        net = serving_net_cents(conn, biz_date, store_code) if status == "closed" else 0
        link = conn.execute(
            "SELECT * FROM receipt_active_links WHERE biz_date = ? AND store_code = ?",
            (biz_date, store_code),
        ).fetchone()
        if link is None:
            return StoreDayReconciliationOut(
                biz_date=biz_date,
                store_code=store_code,
                store_day_status=status,
                net_cents=net,
                written_off=False,
            )
        batch = conn.execute(
            "SELECT revision FROM receipt_batches WHERE id = ?",
            (link["batch_id"],),
        ).fetchone()
        receipt = conn.execute(
            "SELECT amount_cents FROM receipts WHERE id = ?",
            (link["receipt_id"],),
        ).fetchone()
        return StoreDayReconciliationOut(
            biz_date=biz_date,
            store_code=store_code,
            store_day_status=status,
            net_cents=net,
            written_off=True,
            bank_batch_no=link["bank_batch_no"],
            revision=batch["revision"],
            receipt_no=link["receipt_no"],
            receipt_amount_cents=receipt["amount_cents"],
            linked_at=link["linked_at"],
        )
