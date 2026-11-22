from decimal import Decimal
from io import BytesIO

import psycopg2
from fastapi import HTTPException
from psycopg2.extras import RealDictCursor

from Core.logger import get_logger
from Utils.billing_helpers import get_db_connection, serialize_row

logger = get_logger(__name__)
ZERO = Decimal("0.00")


def _money(value):
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def _general_balance(cursor, advance_id):
    cursor.execute("""
        SELECT
            pa.amount
            - COALESCE(SUM(t.amount) FILTER (
                WHERE t.source_account = 'GENERAL_ADVANCE'
            ), 0)
            + COALESCE(SUM(t.amount) FILTER (
                WHERE t.destination_account = 'GENERAL_ADVANCE'
            ), 0) AS available
        FROM public.patient_advances pa
        LEFT JOIN public.patient_advance_transactions t
            ON t.advance_id = pa.id
        WHERE pa.id = %s
        GROUP BY pa.id, pa.amount
    """, (advance_id,))
    row = cursor.fetchone()
    return _money(row["available"] if row else 0)


def _patient_advance_rows(cursor, patient_id, lock=False):
    cursor.execute(f"""
        SELECT pa.id, pa.receipt_number, pa.amount, pa.collected_at
        FROM public.patient_advances pa
        WHERE pa.patient_id = %s
        ORDER BY pa.collected_at ASC, pa.id ASC
        {"FOR UPDATE OF pa" if lock else ""}
    """, (patient_id,))
    rows = cursor.fetchall()
    result = []
    for row in rows:
        available = _general_balance(cursor, row["id"])
        if available > ZERO:
            result.append({**dict(row), "available": available})
    return result


def _allocate_general_advance(
    cursor, patient_id, amount, bill_id, bill_type, user_id,
    notes=None, bill_amount=None, reference_number=None
):
    """Allocate advance directly to a bill first; only the IP excess becomes deposit."""
    total_to_consume = _money(amount)
    bill_remaining = _money(bill_amount if bill_amount is not None else amount)
    if bill_remaining > total_to_consume:
        raise HTTPException(status_code=422, detail="Bill allocation cannot exceed the advance amount.")

    advances = _patient_advance_rows(cursor, patient_id, lock=True)
    total_available = sum((row["available"] for row in advances), ZERO)
    if total_available < total_to_consume:
        raise HTTPException(
            status_code=422,
            detail=f"Insufficient patient advance. Available balance is ₹{total_available:.2f}.",
        )

    remaining = total_to_consume
    allocations = []
    for advance in advances:
        if remaining <= ZERO:
            break
        receipt_available = advance["available"]
        receipt_use = min(receipt_available, remaining)
        bill_use = min(receipt_use, bill_remaining)
        deposit_use = receipt_use - bill_use
        transaction_ids = []

        if bill_use > ZERO:
            cursor.execute("""
                INSERT INTO public.patient_advance_transactions (
                    advance_id, transaction_type, amount,
                    source_account, destination_account, bill_id,
                    reference_number, notes, created_by
                )
                VALUES (%s, 'OP_BILL_PAYMENT', %s,
                        'GENERAL_ADVANCE', 'BILL', %s, %s, %s, %s)
                RETURNING id
            """, (advance["id"], bill_use, bill_id, reference_number, notes, user_id))
            transaction_ids.append(cursor.fetchone()["id"])
            bill_remaining -= bill_use

        if deposit_use > ZERO:
            if str(bill_type).upper() != "IP":
                raise HTTPException(status_code=422, detail="Advance amount cannot exceed an OP bill's outstanding balance.")
            cursor.execute("""
                INSERT INTO public.patient_advance_transactions (
                    advance_id, transaction_type, amount,
                    source_account, destination_account, bill_id,
                    reference_number, notes, created_by
                )
                VALUES (%s, 'IP_DEPOSIT_TRANSFER', %s,
                        'GENERAL_ADVANCE', 'IP_DEPOSIT', %s, %s, %s, %s)
                RETURNING id
            """, (advance["id"], deposit_use, bill_id, reference_number, notes, user_id))
            transaction_ids.append(cursor.fetchone()["id"])

        allocations.append({
            "advance_id": advance["id"],
            "receipt_number": advance["receipt_number"],
            "amount": float(receipt_use),
            "bill_amount": float(bill_use),
            "deposit_amount": float(deposit_use),
            "transaction_ids": transaction_ids,
        })
        remaining -= receipt_use

    if bill_remaining > ZERO:
        raise HTTPException(status_code=422, detail="Unable to allocate the requested bill payment from the available advance.")
    return allocations


def create_advance(data, created_by):
    connection = get_db_connection()
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    "SELECT id, patient_id, name FROM public.patients WHERE id = %s FOR SHARE",
                    (data["patient_id"],),
                )
                patient = cursor.fetchone()
                if not patient:
                    raise HTTPException(status_code=404, detail="Patient not found.")

                cursor.execute("""
                    INSERT INTO public.patient_advances (
                        patient_id, amount, payment_method,
                        reference_number, notes, collected_by
                    )
                    VALUES (%s, %s, %s, %s, %s, %s)
                    RETURNING *
                """, (
                    data["patient_id"], data["amount"], data["payment_method"],
                    data.get("reference_number"), data.get("notes"), created_by,
                ))
                row = dict(cursor.fetchone())
                row.update({
                    "patient_name": patient["name"],
                    "patient_db_id": patient["id"],
                    "patient_id": patient["patient_id"],
                    "available_balance": float(row["amount"]),
                    "utilized_amount": 0.0,
                    "ip_deposit_balance": 0.0,
                })
                return serialize_row(row)
    except HTTPException:
        raise
    except psycopg2.Error:
        logger.exception("Unable to record patient advance.")
        raise HTTPException(status_code=500, detail="Unable to record advance.") from None
    finally:
        connection.close()


def list_advances(page=1, page_size=10, search=None, payment_method=None,
                  date_from=None, date_to=None, status_filter=None):
    connection = get_db_connection()
    movement_cte = """
        WITH movements AS (
            SELECT
                advance_id,
                COALESCE(SUM(amount) FILTER (
                    WHERE source_account = 'GENERAL_ADVANCE'
                ), 0) AS general_out,
                COALESCE(SUM(amount) FILTER (
                    WHERE destination_account = 'GENERAL_ADVANCE'
                ), 0) AS general_in,
                COALESCE(SUM(amount) FILTER (
                    WHERE source_account = 'GENERAL_ADVANCE'
                      AND destination_account IN ('BILL', 'IP_DEPOSIT')
                ), 0) AS utilized,
                COALESCE(SUM(amount) FILTER (
                    WHERE transaction_type = 'ADVANCE_REFUND'
                ), 0) AS refunded,
                COALESCE(SUM(amount) FILTER (
                    WHERE transaction_type = 'IP_DEPOSIT_TRANSFER'
                ), 0) AS ip_deposit_transferred,
                COALESCE(SUM(amount) FILTER (
                    WHERE destination_account = 'IP_DEPOSIT'
                ), 0)
                - COALESCE(SUM(amount) FILTER (
                    WHERE source_account = 'IP_DEPOSIT'
                ), 0) AS ip_deposit_balance
            FROM public.patient_advance_transactions
            GROUP BY advance_id
        )
    """
    try:
        conditions, params = [], []
        if search and search.strip():
            term = f"%{search.strip()}%"
            conditions.append("(pa.receipt_number ILIKE %s OR p.patient_id ILIKE %s OR p.name ILIKE %s OR p.mobile ILIKE %s)")
            params.extend([term] * 4)
        if payment_method:
            conditions.append("pa.payment_method = %s")
            params.append(payment_method)
        if date_from:
            conditions.append("pa.collected_at >= %s::date")
            params.append(date_from)
        if date_to:
            conditions.append("pa.collected_at < (%s::date + INTERVAL '1 day')")
            params.append(date_to)

        balance_expr = "(pa.amount - COALESCE(m.general_out, 0) + COALESCE(m.general_in, 0))"
        if status_filter == "Available":
            conditions.append(f"{balance_expr} > 0 AND COALESCE(m.general_out, 0) = 0 AND COALESCE(m.refunded, 0) = 0")
        elif status_filter == "Partially Utilized":
            conditions.append(f"{balance_expr} > 0 AND (COALESCE(m.general_out, 0) > 0 OR COALESCE(m.refunded, 0) > 0)")
        elif status_filter == "Fully Utilized":
            conditions.append(f"{balance_expr} <= 0")

        where = "WHERE " + " AND ".join(conditions) if conditions else ""

        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(f"""
                {movement_cte}
                SELECT COUNT(*) AS total
                FROM public.patient_advances pa
                JOIN public.patients p ON p.id = pa.patient_id
                LEFT JOIN movements m ON m.advance_id = pa.id
                {where}
            """, params)
            total = cursor.fetchone()["total"]

            # KPI summary is a lifetime portfolio view and intentionally
            # does not change with table search/date/status filters.
            cursor.execute("""
                WITH per_advance AS (
                    SELECT
                        pa.id,
                        pa.amount,
                        COALESCE(SUM(t.amount) FILTER (
                            WHERE t.source_account = 'GENERAL_ADVANCE'
                        ), 0) AS general_out,
                        COALESCE(SUM(t.amount) FILTER (
                            WHERE t.destination_account = 'GENERAL_ADVANCE'
                        ), 0) AS general_in
                    FROM public.patient_advances pa
                    LEFT JOIN public.patient_advance_transactions t
                        ON t.advance_id = pa.id
                    GROUP BY pa.id, pa.amount
                )
                SELECT
                    COALESCE((SELECT SUM(amount)
                              FROM public.patient_advances), 0) AS total_collected,
                    COALESCE(SUM(amount - general_out + general_in), 0)
                        AS general_available,
                    COALESCE((
                        SELECT SUM(amount)
                        FROM public.patient_advance_transactions
                        WHERE source_account = 'GENERAL_ADVANCE'
                          AND destination_account IN ('BILL', 'IP_DEPOSIT')
                    ), 0) AS total_utilized,
                    COALESCE((
                        SELECT SUM(amount)
                        FROM public.patient_advance_transactions
                        WHERE transaction_type = 'ADVANCE_REFUND'
                    ), 0) AS total_refunded,
                    COALESCE((
                        SELECT SUM(amount)
                        FROM public.patient_advance_transactions
                        WHERE transaction_type = 'IP_DEPOSIT_TRANSFER'
                    ), 0) AS total_ip_deposit_transferred
                FROM per_advance
            """)
            summary = serialize_row(dict(cursor.fetchone()))

            cursor.execute(f"""
                {movement_cte}
                SELECT
                    pa.id, pa.receipt_number, pa.patient_id, pa.amount,
                    pa.payment_method, pa.reference_number, pa.notes,
                    pa.collected_at, pa.created_at, pa.collected_by,
                    u.full_name AS collected_by_name,
                    p.patient_id AS patient_uhid, p.name AS patient_name,
                    p.mobile AS patient_mobile,
                    COALESCE(m.general_out, 0) AS general_out,
                    COALESCE(m.general_in, 0) AS general_in,
                    COALESCE(m.utilized, 0) AS utilized_amount,
                    COALESCE(m.refunded, 0) AS refunded_amount,
                    COALESCE(m.ip_deposit_balance, 0) AS ip_deposit_balance,
                    {balance_expr} AS available_balance
                FROM public.patient_advances pa
                JOIN public.patients p ON p.id = pa.patient_id
                LEFT JOIN public.users u ON u.id = pa.collected_by
                LEFT JOIN movements m ON m.advance_id = pa.id
                {where}
                ORDER BY pa.collected_at DESC, pa.id DESC
                LIMIT %s OFFSET %s
            """, params + [page_size, (page - 1) * page_size])
            items = [serialize_row(dict(row)) for row in cursor.fetchall()]

        return {
            "items": items,
            "summary": {
                "total_collected": float(summary["total_collected"] or 0),
                "general_available": float(summary["general_available"] or 0),
                "total_utilized": float(summary["total_utilized"] or 0),
                "total_refunded": float(summary["total_refunded"] or 0),
                "total_ip_deposit_transferred": float(summary["total_ip_deposit_transferred"] or 0),
            },
            "pagination": {
                "page": page, "page_size": page_size, "total": total,
                "total_pages": (total + page_size - 1) // page_size,
            },
        }
    except psycopg2.Error:
        logger.exception("Unable to list patient advances.")
        raise HTTPException(status_code=500, detail="Unable to retrieve advances.") from None
    finally:
        connection.close()


def get_advance(advance_id):
    connection = get_db_connection()
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                SELECT pa.*, p.patient_id AS patient_uhid, p.name AS patient_name,
                       p.mobile AS patient_mobile, p.date_of_birth, p.gender,
                       p.address, p.pincode, u.full_name AS collected_by_name
                FROM public.patient_advances pa
                JOIN public.patients p ON p.id = pa.patient_id
                LEFT JOIN public.users u ON u.id = pa.collected_by
                WHERE pa.id = %s
            """, (advance_id,))
            advance = cursor.fetchone()
            if not advance:
                raise HTTPException(status_code=404, detail="Advance receipt not found.")
            advance = dict(advance)
            cursor.execute("""
                SELECT
                    t.id, t.transaction_number, t.advance_id, t.transaction_type, t.amount,
                    t.source_account, t.destination_account, t.bill_id,
                    t.related_transaction_id, t.reference_number, t.notes,
                    t.created_by, t.created_at,
                    b.bill_number, b.bill_type, b.op_number, b.ip_number,
                    u.full_name AS created_by_name
                FROM public.patient_advance_transactions t
                LEFT JOIN public.bills b ON b.id = t.bill_id
                LEFT JOIN public.users u ON u.id = t.created_by
                WHERE t.advance_id = %s
                ORDER BY t.created_at ASC, t.id ASC
            """, (advance_id,))
            transactions = [serialize_row(dict(row)) for row in cursor.fetchall()]
            balance = _general_balance(cursor, advance_id)
            advance["available_balance"] = float(balance)
            advance["transactions"] = transactions
            advance["utilized_amount"] = float(sum(
                (_money(t["amount"]) for t in transactions
                 if t["transaction_type"] in ("OP_BILL_PAYMENT", "IP_DEPOSIT_TRANSFER")), ZERO
            ))
            return serialize_row(advance)
    finally:
        connection.close()


def get_patient_balance(patient_id):
    connection = get_db_connection()
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                "SELECT id FROM public.patients WHERE id = %s",
                (patient_id,),
            )
            if not cursor.fetchone():
                raise HTTPException(status_code=404, detail="Patient not found.")

            # Current General Advance balance is the remaining amount after
            # bill applications, IP Deposit transfers, and advance refunds.
            advances = _patient_advance_rows(cursor, patient_id)
            general = sum((row["available"] for row in advances), ZERO)

            # Historical patient-level totals. A transfer from General Advance
            # to IP Deposit is counted once as utilization. Later
            # IP_DEPOSIT_USED transactions are deliberately excluded.
            cursor.execute("""
                SELECT
                    COALESCE((
                        SELECT SUM(pa.amount)
                        FROM public.patient_advances pa
                        WHERE pa.patient_id = %s
                    ), 0) AS total_advance_added,
                    COALESCE((
                        SELECT SUM(t.amount)
                        FROM public.patient_advance_transactions t
                        JOIN public.patient_advances pa ON pa.id = t.advance_id
                        WHERE pa.patient_id = %s
                          AND t.source_account = 'GENERAL_ADVANCE'
                          AND t.destination_account IN ('BILL', 'IP_DEPOSIT')
                    ), 0) AS total_advance_utilized,
                    COALESCE((
                        SELECT SUM(t.amount)
                        FROM public.patient_advance_transactions t
                        JOIN public.patient_advances pa ON pa.id = t.advance_id
                        WHERE pa.patient_id = %s
                          AND t.transaction_type = 'ADVANCE_REFUND'
                    ), 0) AS total_advance_refunded
            """, (patient_id, patient_id, patient_id))
            totals = cursor.fetchone() or {}

            cursor.execute("""
                SELECT
                    b.id AS ip_bill_id, b.bill_number, b.ip_number, b.discharge_date,
                    COALESCE(SUM(t.amount) FILTER (
                        WHERE t.destination_account = 'IP_DEPOSIT'
                    ), 0)
                    - COALESCE(SUM(t.amount) FILTER (
                        WHERE t.source_account = 'IP_DEPOSIT'
                    ), 0) AS deposit_balance
                FROM public.bills b
                JOIN public.patient_advance_transactions t ON t.bill_id = b.id
                JOIN public.patient_advances pa ON pa.id = t.advance_id
                WHERE b.patient_db_id = %s AND b.bill_type = 'IP'
                GROUP BY b.id, b.bill_number, b.ip_number
                HAVING (
                    COALESCE(SUM(t.amount) FILTER (
                        WHERE t.destination_account = 'IP_DEPOSIT'
                    ), 0)
                    - COALESCE(SUM(t.amount) FILTER (
                        WHERE t.source_account = 'IP_DEPOSIT'
                    ), 0)
                ) > 0
                ORDER BY b.id DESC
            """, (patient_id,))
            deposits = [serialize_row(dict(row)) for row in cursor.fetchall()]

            # Also include retained cash/UPI/card overpayments. These are stored
            # in bill_payments, not in patient_advance_transactions.
            cursor.execute("""
                SELECT
                    b.id AS ip_bill_id,
                    b.bill_number,
                    GREATEST(
                        COALESCE(pay.gross_paid, 0)
                        - COALESCE(ref.total_refunded, 0)
                        - COALESCE(b.total_amount, 0),
                        0
                    ) AS deposit_balance
                FROM public.bills b
                LEFT JOIN (
                    SELECT bill_id, SUM(COALESCE(bill_applied_amount, amount)) AS gross_paid
                    FROM public.bill_payments
                    GROUP BY bill_id
                ) pay ON pay.bill_id = b.id
                LEFT JOIN (
                    SELECT bill_id, SUM(refund_amount) AS total_refunded
                    FROM public.payment_refunds
                    GROUP BY bill_id
                ) ref ON ref.bill_id = b.id
                WHERE b.patient_db_id = %s AND b.bill_type = 'IP'
            """, (patient_id,))
            payment_overpayments = [
                serialize_row(dict(row)) for row in cursor.fetchall()
            ]

            ledger_total = sum(
                (_money(d["deposit_balance"]) for d in deposits), ZERO
            )
            payment_overpayment_total = sum(
                (_money(d["deposit_balance"]) for d in payment_overpayments), ZERO
            )

            return {
                "patient_id": patient_id,
                "general_advance_balance": float(general),
                "current_advance_balance": float(general),
                "total_advance_added": float(_money(totals.get("total_advance_added"))),
                "total_advance_utilized": float(_money(totals.get("total_advance_utilized"))),
                "total_advance_refunded": float(_money(totals.get("total_advance_refunded"))),
                "ip_deposit_balance": float(ledger_total + payment_overpayment_total),
                "ip_deposits": deposits,
                "ip_payment_overpayments": payment_overpayments,
            }
    finally:
        connection.close()


def get_dashboard_summary():
    """Return lifetime advance balances plus today's advance cash movements."""
    connection = get_db_connection()
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                WITH per_advance AS (
                    SELECT
                        pa.id,
                        pa.amount,
                        COALESCE(SUM(t.amount) FILTER (
                            WHERE t.source_account = 'GENERAL_ADVANCE'
                        ), 0) AS general_out,
                        COALESCE(SUM(t.amount) FILTER (
                            WHERE t.destination_account = 'GENERAL_ADVANCE'
                        ), 0) AS general_in
                    FROM public.patient_advances pa
                    LEFT JOIN public.patient_advance_transactions t
                        ON t.advance_id = pa.id
                    GROUP BY pa.id, pa.amount
                )
                SELECT
                    COALESCE((SELECT SUM(amount)
                              FROM public.patient_advances), 0) AS total_collected,
                    COALESCE(SUM(amount - general_out + general_in), 0)
                        AS general_available,
                    COALESCE((
                        SELECT SUM(t.amount)
                        FROM public.patient_advance_transactions t
                        WHERE t.source_account = 'GENERAL_ADVANCE'
                          AND t.destination_account IN ('BILL', 'IP_DEPOSIT')
                    ), 0) AS total_utilized,
                    COALESCE((
                        SELECT SUM(t.amount)
                        FROM public.patient_advance_transactions t
                        WHERE t.transaction_type = 'IP_DEPOSIT_TRANSFER'
                    ), 0) AS total_ip_deposit_transferred,
                    COALESCE((
                        SELECT SUM(t.amount)
                        FROM public.patient_advance_transactions t
                        WHERE t.transaction_type = 'ADVANCE_REFUND'
                    ), 0) AS total_refunded,
                    COALESCE((
                        SELECT SUM(t.amount)
                        FROM public.patient_advance_transactions t
                        WHERE t.transaction_type = 'ADVANCE_REFUND'
                    ), 0) AS advance_refunded,
                    COALESCE((
                        SELECT SUM(pa.amount)
                        FROM public.patient_advances pa
                        WHERE pa.collected_at >= CURRENT_DATE
                          AND pa.collected_at < CURRENT_DATE + INTERVAL '1 day'
                    ), 0) AS collected_today,
                    COALESCE((
                        SELECT SUM(t.amount)
                        FROM public.patient_advance_transactions t
                        WHERE t.transaction_type = 'ADVANCE_REFUND'
                          AND t.created_at >= CURRENT_DATE
                          AND t.created_at < CURRENT_DATE + INTERVAL '1 day'
                    ), 0) AS advance_refunded_today
                FROM per_advance
            """)
            return serialize_row(dict(cursor.fetchone()))
    finally:
        connection.close()


def record_advance_bill_payment(bill_id, patient_id, amount, created_by, notes=None,
                                payment_method="Advance", reference_number=None):
    amount = _money(amount)
    connection = get_db_connection()
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("""
                    SELECT id, patient_db_id, bill_type, total_amount, bill_number
                    FROM public.bills WHERE id = %s FOR UPDATE
                """, (bill_id,))
                bill = cursor.fetchone()
                if not bill:
                    raise HTTPException(status_code=404, detail="Bill not found.")
                if bill["patient_db_id"] != patient_id:
                    raise HTTPException(status_code=422, detail="Selected patient does not belong to this bill.")
                if payment_method == "IP Deposit" and bill["bill_type"] != "IP":
                    raise HTTPException(status_code=422, detail="IP deposit can only be used for an IP bill.")

                cursor.execute("""
                    SELECT
                        COALESCE((SELECT SUM(COALESCE(bp.bill_applied_amount, bp.amount))
                                  FROM public.bill_payments bp WHERE bp.bill_id = %s), 0)
                        + COALESCE((SELECT SUM(t.amount)
                                    FROM public.patient_advance_transactions t
                                    WHERE t.bill_id = %s AND t.transaction_type = 'IP_DEPOSIT_USED'), 0)
                        - COALESCE((SELECT SUM(r.amount)
                                    FROM public.patient_advance_transactions r
                                    JOIN public.patient_advance_transactions original
                                      ON original.id = r.related_transaction_id
                                    WHERE original.bill_id = %s
                                      AND original.transaction_type = 'IP_DEPOSIT_USED'
                                      AND r.transaction_type = 'REVERSAL'
                                      AND r.source_account = 'BILL'
                                      AND r.destination_account = 'IP_DEPOSIT'), 0)
                        AS gross_paid
                """, (bill_id, bill_id, bill_id))
                gross_paid = _money(cursor.fetchone()["gross_paid"])
                outstanding = max(_money(bill["total_amount"]) - gross_paid, ZERO)
                if payment_method == "IP Deposit" and amount > outstanding:
                    raise HTTPException(
                        status_code=422,
                        detail=f"IP deposit payment cannot exceed the outstanding bill balance of ₹{outstanding:.2f}.",
                    )
                if bill["bill_type"] == "OP" and amount > outstanding:
                    raise HTTPException(
                        status_code=422,
                        detail=f"OP bill payment cannot exceed the outstanding bill balance of ₹{outstanding:.2f}.",
                    )

                allocations = []
                bill_payment_amount = amount
                deposit_created = ZERO
                if payment_method == "Advance":
                    # Keep the complete Advance application on the receipt,
                    # but only the bill portion contributes to bill settlement.
                    # IP excess is separately tracked by IP_DEPOSIT_TRANSFER.
                    bill_payment_amount = min(amount, outstanding)
                    deposit_created = amount - bill_payment_amount
                    allocations = _allocate_general_advance(
                        cursor, patient_id, amount, bill_id,
                        bill["bill_type"], created_by, notes,
                        bill_amount=bill_payment_amount, reference_number=reference_number,
                    )
                else:
                    allocations = _allocate_ip_deposit(
                        cursor, patient_id, amount, bill_id, created_by, notes, reference_number,
                    )
                    bill_payment_amount = amount

                # Keep only staff-entered notes on the patient receipt.
                receipt_notes = notes
                cursor.execute("""
                    INSERT INTO public.bill_payments (
                        bill_id, amount, bill_applied_amount,
                        deposit_transferred_amount, payment_method,
                        reference_number, notes, created_by
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id, receipt_number, payment_date, amount,
                              bill_applied_amount, deposit_transferred_amount,
                              payment_method, reference_number, notes
                """, (
                    bill_id,
                    amount if payment_method == "Advance" else bill_payment_amount,
                    bill_payment_amount,
                    deposit_created,
                    payment_method,
                    reference_number,
                    receipt_notes,
                    created_by,
                ))
                payment = dict(cursor.fetchone())

                # Preserve the existing OP bill finalization timestamp behavior
                # when an advance is the payment that settles the bill.
                if (
                    bill["bill_type"] == "OP"
                    and gross_paid < _money(bill["total_amount"])
                    and gross_paid + bill_payment_amount >= _money(bill["total_amount"])
                ):
                    cursor.execute("""
                        UPDATE public.bills
                        SET bill_date = %s
                        WHERE id = %s AND bill_date IS NULL
                    """, (payment["payment_date"], bill_id))

                payment["allocations"] = allocations
                payment["bill_payment_amount"] = float(bill_payment_amount)
                payment["ip_deposit_amount"] = float(deposit_created)
                return serialize_row(payment)
    except HTTPException:
        raise
    except psycopg2.Error:
        logger.exception("Unable to apply advance to bill %s.", bill_id)
        raise HTTPException(status_code=500, detail="Unable to apply advance to bill.") from None
    finally:
        connection.close()


def _allocate_ip_deposit(cursor, patient_id, amount, bill_id, user_id, notes=None, reference_number=None):
    remaining = _money(amount)
    cursor.execute("""
        SELECT pa.id, pa.receipt_number, pa.amount, pa.collected_at
        FROM public.patient_advances pa
        WHERE pa.patient_id = %s
        ORDER BY pa.collected_at ASC, pa.id ASC
        FOR UPDATE OF pa
    """, (patient_id,))
    advances = cursor.fetchall()
    allocations = []
    for advance in advances:
        cursor.execute("""
            SELECT
                COALESCE(SUM(amount) FILTER (
                    WHERE destination_account = 'IP_DEPOSIT'
                ), 0)
                - COALESCE(SUM(amount) FILTER (
                    WHERE source_account = 'IP_DEPOSIT'
                ), 0) AS balance
            FROM public.patient_advance_transactions
            WHERE advance_id = %s AND bill_id = %s
        """, (advance["id"], bill_id))
        deposit_balance = _money(cursor.fetchone()["balance"])
        used = min(max(deposit_balance, ZERO), remaining)
        if used <= ZERO:
            continue
        cursor.execute("""
            INSERT INTO public.patient_advance_transactions (
                advance_id, transaction_type, amount,
                source_account, destination_account, bill_id,
                reference_number, notes, created_by
            )
            VALUES (%s, 'IP_DEPOSIT_USED', %s,
                    'IP_DEPOSIT', 'BILL', %s, %s, %s, %s)
            RETURNING id
        """, (advance["id"], used, bill_id, reference_number, notes, user_id))
        allocations.append({
            "advance_id": advance["id"],
            "receipt_number": advance["receipt_number"],
            "amount": float(used),
            "transaction_id": cursor.fetchone()["id"],
        })
        remaining -= used
        if remaining <= ZERO:
            break
    if remaining > ZERO:
        total = _money(amount) - remaining
        raise HTTPException(
            status_code=422,
            detail=f"Insufficient IP deposit. Available deposit is ₹{total:.2f}.",
        )
    return allocations



def auto_apply_ip_deposit_to_bill(cursor, bill_id, patient_id, created_by, notes=None):
    """Apply this admission's IP deposit as an internal ledger adjustment only."""
    cursor.execute("""
        SELECT id, patient_db_id, bill_type, total_amount
        FROM public.bills WHERE id = %s FOR UPDATE
    """, (bill_id,))
    bill = cursor.fetchone()
    if not bill:
        raise HTTPException(status_code=404, detail="Bill not found.")
    if str(bill.get("bill_type") or "").upper() != "IP":
        return {"amount_used": 0.0, "allocations": []}
    if bill["patient_db_id"] != patient_id:
        raise HTTPException(status_code=422, detail="Patient does not belong to this IP bill.")

    cursor.execute("""
        SELECT
            COALESCE((SELECT SUM(COALESCE(bp.bill_applied_amount, bp.amount))
                      FROM public.bill_payments bp WHERE bp.bill_id = %s), 0)
            + COALESCE((SELECT SUM(t.amount)
                        FROM public.patient_advance_transactions t
                        WHERE t.bill_id = %s AND t.transaction_type = 'IP_DEPOSIT_USED'), 0)
            - COALESCE((SELECT SUM(r.amount)
                        FROM public.patient_advance_transactions r
                        JOIN public.patient_advance_transactions original
                          ON original.id = r.related_transaction_id
                        WHERE original.bill_id = %s
                          AND original.transaction_type = 'IP_DEPOSIT_USED'
                          AND r.transaction_type = 'REVERSAL'
                          AND r.source_account = 'BILL'
                          AND r.destination_account = 'IP_DEPOSIT'), 0)
            AS settled_amount
    """, (bill_id, bill_id, bill_id))
    settled = _money(cursor.fetchone()["settled_amount"])
    total = _money(bill["total_amount"])

    # Restore deposit previously used if the bill total was reduced.
    excess = max(settled - total, ZERO)
    if excess > ZERO:
        cursor.execute("""
            SELECT t.id, t.advance_id, t.amount,
                   COALESCE((SELECT SUM(r.amount)
                             FROM public.patient_advance_transactions r
                             WHERE r.related_transaction_id = t.id
                               AND r.transaction_type = 'REVERSAL'), 0) AS reversed_amount
            FROM public.patient_advance_transactions t
            WHERE t.bill_id = %s AND t.transaction_type = 'IP_DEPOSIT_USED'
            ORDER BY t.created_at DESC, t.id DESC
            FOR UPDATE
        """, (bill_id,))
        for used_row in cursor.fetchall():
            reversible = max(_money(used_row["amount"]) - _money(used_row["reversed_amount"]), ZERO)
            # Reverse the complete remaining source movement. The normal
            # allocation pass below will immediately re-apply only what the
            # revised bill still needs, leaving the exact excess in deposit.
            restore = reversible
            if restore <= ZERO:
                continue
            cursor.execute("""
                INSERT INTO public.patient_advance_transactions (
                    advance_id, transaction_type, amount,
                    source_account, destination_account, bill_id,
                    related_transaction_id, notes, created_by
                ) VALUES (%s, 'REVERSAL', %s, 'BILL', 'IP_DEPOSIT',
                          %s, %s, NULL, %s)
            """, (used_row["advance_id"], restore, bill_id, used_row["id"], created_by))
            excess -= restore
            if excess <= ZERO:
                break

    cursor.execute("""
        SELECT
            COALESCE((SELECT SUM(COALESCE(bp.bill_applied_amount, bp.amount))
                      FROM public.bill_payments bp WHERE bp.bill_id = %s), 0)
            + COALESCE((SELECT SUM(t.amount)
                        FROM public.patient_advance_transactions t
                        WHERE t.bill_id = %s AND t.transaction_type = 'IP_DEPOSIT_USED'), 0)
            - COALESCE((SELECT SUM(r.amount)
                        FROM public.patient_advance_transactions r
                        JOIN public.patient_advance_transactions original
                          ON original.id = r.related_transaction_id
                        WHERE original.bill_id = %s
                          AND original.transaction_type = 'IP_DEPOSIT_USED'
                          AND r.transaction_type = 'REVERSAL'
                          AND r.source_account = 'BILL'
                          AND r.destination_account = 'IP_DEPOSIT'), 0)
            AS settled_amount
    """, (bill_id, bill_id, bill_id))
    settled = _money(cursor.fetchone()["settled_amount"])
    outstanding = max(total - settled, ZERO)
    if outstanding <= ZERO:
        return {"amount_used": 0.0, "allocations": []}

    cursor.execute("""
        SELECT
            COALESCE(SUM(t.amount) FILTER (WHERE t.destination_account = 'IP_DEPOSIT'), 0)
            - COALESCE(SUM(t.amount) FILTER (WHERE t.source_account = 'IP_DEPOSIT'), 0) AS available
        FROM public.patient_advance_transactions t
        JOIN public.patient_advances pa ON pa.id = t.advance_id
        WHERE pa.patient_id = %s AND t.bill_id = %s
    """, (patient_id, bill_id))
    available = max(_money(cursor.fetchone()["available"]), ZERO)
    amount_to_use = min(outstanding, available)
    if amount_to_use <= ZERO:
        return {"amount_used": 0.0, "allocations": []}

    allocations = _allocate_ip_deposit(
        cursor, patient_id, amount_to_use, bill_id, created_by,
        notes=None, reference_number=None,
    )
    return {"amount_used": float(amount_to_use), "allocations": allocations}


def refund_advance(advance_id, data, created_by):
    amount = _money(data["amount"])
    connection = get_db_connection()
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("SELECT id FROM public.patient_advances WHERE id = %s FOR UPDATE", (advance_id,))
                if not cursor.fetchone():
                    raise HTTPException(status_code=404, detail="Advance receipt not found.")
                available = _general_balance(cursor, advance_id)
                if amount > available:
                    raise HTTPException(status_code=422, detail=f"Refund exceeds available advance balance of ₹{available:.2f}.")
                cursor.execute("""
                    INSERT INTO public.patient_advance_transactions (
                        advance_id, transaction_type, amount,
                        source_account, destination_account,
                        reference_number, refund_method, refund_reason,
                        notes, created_by
                    )
                    VALUES (%s, 'ADVANCE_REFUND', %s,
                            'GENERAL_ADVANCE', 'PATIENT', %s, %s, %s, %s, %s)
                    RETURNING id, created_at
                """, (
                    advance_id, amount, data.get("reference_number"),
                    data["refund_method"], data["reason"],
                    data.get("notes"), created_by,
                ))
                return serialize_row(dict(cursor.fetchone()))
    except HTTPException:
        raise
    except psycopg2.Error:
        logger.exception("Unable to refund advance %s.", advance_id)
        raise HTTPException(status_code=500, detail="Unable to refund advance.") from None
    finally:
        connection.close()



def refund_patient_advance_balance(patient_id, source, amount, refund_method,
                                   reason, created_by, reference_number=None, notes=None,
                                   ip_bill_id=None):
    amount = _money(amount)
    source = str(source or "").upper()
    if source not in {"GENERAL_ADVANCE", "IP_DEPOSIT"}:
        raise HTTPException(status_code=422, detail="Select a valid refund source.")
    connection = get_db_connection()
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("SELECT id FROM public.patients WHERE id = %s FOR SHARE", (patient_id,))
                if not cursor.fetchone():
                    raise HTTPException(status_code=404, detail="Patient not found.")

                if source == "GENERAL_ADVANCE":
                    advances = _patient_advance_rows(cursor, patient_id, lock=True)
                    available_total = sum((row["available"] for row in advances), ZERO)
                    if amount > available_total:
                        raise HTTPException(status_code=422, detail=f"Refund exceeds available general advance of ₹{available_total:.2f}.")
                    remaining = amount
                    created = []
                    for advance in advances:
                        if remaining <= ZERO:
                            break
                        refunded = min(advance["available"], remaining)
                        cursor.execute("""
                            INSERT INTO public.patient_advance_transactions (
                                advance_id, transaction_type, amount, source_account,
                                destination_account, reference_number, refund_method,
                                refund_reason, notes, created_by
                            ) VALUES (%s, 'ADVANCE_REFUND', %s, 'GENERAL_ADVANCE', 'PATIENT',
                                      %s, %s, %s, %s, %s)
                            RETURNING id, created_at
                        """, (advance["id"], refunded, reference_number,
                              refund_method, reason, notes, created_by))
                        created.append({"advance_id": advance["id"], "receipt_number": advance["receipt_number"],
                                        "amount": float(refunded), **dict(cursor.fetchone())})
                        remaining -= refunded
                    return serialize_row({"source": source, "amount": float(amount), "refund_method": refund_method,
                                           "patient_id": patient_id, "transactions": created})

                if not ip_bill_id:
                    raise HTTPException(status_code=422, detail="Select the IP admission for this deposit refund.")
                cursor.execute("""
                    SELECT id, bill_type, discharge_date FROM public.bills
                    WHERE id = %s AND patient_db_id = %s FOR UPDATE
                """, (ip_bill_id, patient_id))
                bill = cursor.fetchone()
                if not bill or str(bill["bill_type"]).upper() != "IP":
                    raise HTTPException(status_code=404, detail="IP admission not found for this patient.")
                if not bill.get("discharge_date"):
                    raise HTTPException(status_code=409, detail="IP deposit can be refunded only after discharge has been recorded.")

                cursor.execute("SELECT id FROM public.patient_advances WHERE patient_id = %s FOR UPDATE", (patient_id,))
                cursor.fetchall()
                cursor.execute("""
                    SELECT pa.id, pa.receipt_number,
                        COALESCE(SUM(t.amount) FILTER (WHERE t.destination_account = 'IP_DEPOSIT'), 0)
                        - COALESCE(SUM(t.amount) FILTER (WHERE t.source_account = 'IP_DEPOSIT'), 0) AS available
                    FROM public.patient_advances pa
                    JOIN public.patient_advance_transactions t ON t.advance_id = pa.id
                    WHERE pa.patient_id = %s AND t.bill_id = %s
                    GROUP BY pa.id, pa.receipt_number
                    HAVING COALESCE(SUM(t.amount) FILTER (WHERE t.destination_account = 'IP_DEPOSIT'), 0)
                        - COALESCE(SUM(t.amount) FILTER (WHERE t.source_account = 'IP_DEPOSIT'), 0) > 0
                    ORDER BY pa.id
                """, (patient_id, ip_bill_id))
                deposit_rows = cursor.fetchall()
                if deposit_rows:
                    cursor.execute("SELECT id FROM public.patient_advances WHERE id = ANY(%s) FOR UPDATE",
                                   ([row["id"] for row in deposit_rows],))
                available_total = sum((_money(row["available"]) for row in deposit_rows), ZERO)
                if amount > available_total:
                    raise HTTPException(status_code=422, detail=f"Refund exceeds available IP deposit of ₹{available_total:.2f}.")
                remaining = amount
                created = []
                for row in deposit_rows:
                    if remaining <= ZERO:
                        break
                    refunded = min(_money(row["available"]), remaining)
                    cursor.execute("""
                        INSERT INTO public.patient_advance_transactions (
                            advance_id, transaction_type, amount, source_account,
                            destination_account, bill_id, reference_number,
                            refund_method, refund_reason, notes, created_by
                        ) VALUES (%s, 'IP_DEPOSIT_REFUND', %s, 'IP_DEPOSIT', 'PATIENT',
                                  %s, %s, %s, %s, %s, %s)
                        RETURNING id, created_at
                    """, (row["id"], refunded, ip_bill_id, reference_number,
                          refund_method, reason, notes, created_by))
                    created.append({"advance_id": row["id"], "receipt_number": row["receipt_number"],
                                    "amount": float(refunded), **dict(cursor.fetchone())})
                    remaining -= refunded
                return serialize_row({"source": source, "amount": float(amount), "refund_method": refund_method,
                                       "patient_id": patient_id, "ip_bill_id": ip_bill_id, "transactions": created})
    except HTTPException:
        raise
    except psycopg2.Error:
        logger.exception("Unable to refund patient advance balance.")
        raise HTTPException(status_code=500, detail="Unable to record advance refund.") from None
    finally:
        connection.close()

def get_advance_report(report_type="collections", date_from=None, date_to=None, search=None,
                       page=1, page_size=10):
    connection = get_db_connection()
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            if report_type == "balances":
                balance_where = ""
                balance_params = []
                if search and search.strip():
                    term = f"%{search.strip()}%"
                    balance_where = "WHERE (p.patient_id ILIKE %s OR p.name ILIKE %s OR p.mobile ILIKE %s)"
                    balance_params = [term, term, term]
                cursor.execute(f"""
                    WITH per_advance AS (
                        SELECT pa.id, pa.patient_id, pa.amount,
                            pa.amount
                            - COALESCE(SUM(t.amount) FILTER (
                                WHERE t.source_account = 'GENERAL_ADVANCE'
                            ), 0)
                            + COALESCE(SUM(t.amount) FILTER (
                                WHERE t.destination_account = 'GENERAL_ADVANCE'
                            ), 0) AS available
                        FROM public.patient_advances pa
                        LEFT JOIN public.patient_advance_transactions t ON t.advance_id = pa.id
                        GROUP BY pa.id, pa.patient_id, pa.amount
                    )
                    , ledger_deposits AS (
                        SELECT pa.patient_id,
                               COALESCE(SUM(t.amount) FILTER (
                                   WHERE t.destination_account = 'IP_DEPOSIT'
                               ), 0)
                               - COALESCE(SUM(t.amount) FILTER (
                                   WHERE t.source_account = 'IP_DEPOSIT'
                               ), 0) AS ledger_balance
                        FROM public.patient_advances pa
                        JOIN public.patient_advance_transactions t ON t.advance_id = pa.id
                        GROUP BY pa.patient_id
                    ),
                    payment_overpayments AS (
                        SELECT b.patient_db_id AS patient_id,
                               SUM(GREATEST(
                                   COALESCE(pay.gross_paid, 0)
                                   - COALESCE(ref.total_refunded, 0)
                                   - COALESCE(b.total_amount, 0),
                                   0
                               )) AS payment_balance
                        FROM public.bills b
                        LEFT JOIN (
                            SELECT bill_id, SUM(COALESCE(bill_applied_amount, amount)) AS gross_paid
                            FROM public.bill_payments
                            GROUP BY bill_id
                        ) pay ON pay.bill_id = b.id
                        LEFT JOIN (
                            SELECT bill_id, SUM(refund_amount) AS total_refunded
                            FROM public.payment_refunds
                            GROUP BY bill_id
                        ) ref ON ref.bill_id = b.id
                        WHERE b.bill_type = 'IP'
                        GROUP BY b.patient_db_id
                    ),
                    ip_deposits AS (
                        SELECT p.id AS patient_id,
                               COALESCE(ld.ledger_balance, 0)
                               + COALESCE(po.payment_balance, 0) AS ip_deposit_balance
                        FROM public.patients p
                        LEFT JOIN ledger_deposits ld ON ld.patient_id = p.id
                        LEFT JOIN payment_overpayments po ON po.patient_id = p.id
                    )
                    SELECT COUNT(*) OVER() AS _total_count,
                           p.id AS patient_db_id, p.patient_id, p.name AS patient_name,
                           p.mobile,
                           SUM(pa.amount) AS total_collected,
                           SUM(pa.available) AS general_advance_balance,
                           COALESCE(ip.ip_deposit_balance, 0) AS ip_deposit_balance
                    FROM per_advance pa
                    JOIN public.patients p ON p.id = pa.patient_id
                    LEFT JOIN ip_deposits ip ON ip.patient_id = p.id
                    {balance_where}
                    GROUP BY p.id, p.patient_id, p.name, p.mobile, ip.ip_deposit_balance
                    HAVING SUM(pa.available) > 0 OR COALESCE(ip.ip_deposit_balance, 0) > 0
                    ORDER BY general_advance_balance DESC
                    LIMIT %s OFFSET %s
                """, balance_params + [page_size, (page - 1) * page_size])
                rows = [dict(row) for row in cursor.fetchall()]
                total = int(rows[0].pop("_total_count")) if rows else 0
            elif report_type == "refunds":
                conditions = ["t.transaction_type IN ('ADVANCE_REFUND', 'IP_DEPOSIT_REFUND')"]
                params = []
                if date_from:
                    conditions.append("t.created_at >= %s::date")
                    params.append(date_from)
                if date_to:
                    conditions.append("t.created_at < (%s::date + INTERVAL '1 day')")
                    params.append(date_to)
                if search:
                    term = f"%{search.strip()}%"
                    conditions.append("(p.name ILIKE %s OR p.patient_id ILIKE %s OR pa.receipt_number ILIKE %s)")
                    params.extend([term] * 3)
                cursor.execute(f"""
                    SELECT COUNT(*) OVER() AS _total_count,
                           t.id, t.transaction_number, t.transaction_type, t.amount,
                           t.reference_number, t.refund_method, t.refund_reason,
                           t.created_at, t.notes, pa.receipt_number,
                           p.patient_id AS patient_uhid, p.name AS patient_name,
                           b.bill_number, b.bill_type, b.ip_number,
                           u.full_name AS created_by_name
                    FROM public.patient_advance_transactions t
                    JOIN public.patient_advances pa ON pa.id = t.advance_id
                    JOIN public.patients p ON p.id = pa.patient_id
                    LEFT JOIN public.bills b ON b.id = t.bill_id
                    LEFT JOIN public.users u ON u.id = t.created_by
                    WHERE {" AND ".join(conditions)}
                    ORDER BY t.created_at DESC, t.id DESC
                    LIMIT %s OFFSET %s
                """, params + [page_size, (page - 1) * page_size])
                rows = [dict(row) for row in cursor.fetchall()]
                total = int(rows[0].pop("_total_count")) if rows else 0
            elif report_type == "utilization":
                conditions = ["t.transaction_type IN ('OP_BILL_PAYMENT', 'IP_DEPOSIT_TRANSFER', 'IP_DEPOSIT_USED', 'IP_DEPOSIT_RETURN')"]
                params = []
                if date_from:
                    conditions.append("t.created_at >= %s::date")
                    params.append(date_from)
                if date_to:
                    conditions.append("t.created_at < (%s::date + INTERVAL '1 day')")
                    params.append(date_to)
                if search:
                    term = f"%{search.strip()}%"
                    conditions.append("(p.name ILIKE %s OR p.patient_id ILIKE %s OR b.bill_number ILIKE %s OR pa.receipt_number ILIKE %s)")
                    params.extend([term] * 4)
                cursor.execute(f"""
                    SELECT COUNT(*) OVER() AS _total_count,
                           t.id, t.transaction_number, t.transaction_type, t.amount,
                           t.reference_number, t.created_at, t.notes,
                           pa.receipt_number, p.patient_id AS patient_uhid,
                           p.name AS patient_name, b.bill_number, b.bill_type,
                           b.op_number, b.ip_number, u.full_name AS created_by_name
                    FROM public.patient_advance_transactions t
                    JOIN public.patient_advances pa ON pa.id = t.advance_id
                    JOIN public.patients p ON p.id = pa.patient_id
                    LEFT JOIN public.bills b ON b.id = t.bill_id
                    LEFT JOIN public.users u ON u.id = t.created_by
                    WHERE {" AND ".join(conditions)}
                    ORDER BY t.created_at DESC, t.id DESC
                    LIMIT %s OFFSET %s
                """, params + [page_size, (page - 1) * page_size])
                rows = [dict(row) for row in cursor.fetchall()]
                total = int(rows[0].pop("_total_count")) if rows else 0
            else:
                conditions = ["1=1"]
                params = []
                if date_from:
                    conditions.append("pa.collected_at >= %s::date")
                    params.append(date_from)
                if date_to:
                    conditions.append("pa.collected_at < (%s::date + INTERVAL '1 day')")
                    params.append(date_to)
                if search:
                    term = f"%{search.strip()}%"
                    conditions.append("(p.name ILIKE %s OR p.patient_id ILIKE %s OR pa.receipt_number ILIKE %s)")
                    params.extend([term] * 3)
                cursor.execute(f"""
                    SELECT COUNT(*) OVER() AS _total_count,
                           pa.receipt_number, pa.amount, pa.payment_method,
                           pa.reference_number, pa.collected_at,
                           p.patient_id AS patient_uhid, p.name AS patient_name,
                           u.full_name AS collected_by_name
                    FROM public.patient_advances pa
                    JOIN public.patients p ON p.id = pa.patient_id
                    LEFT JOIN public.users u ON u.id = pa.collected_by
                    WHERE {" AND ".join(conditions)}
                    ORDER BY pa.collected_at DESC, pa.id DESC
                    LIMIT %s OFFSET %s
                """, params + [page_size, (page - 1) * page_size])
                rows = [dict(row) for row in cursor.fetchall()]
                total = int(rows[0].pop("_total_count")) if rows else 0
            for row in rows:
                row.pop("_total_count", None)
            paged_rows = [serialize_row(row) for row in rows]
            return {
                "report_type": report_type,
                "items": paged_rows,
                "total": total,
                "page": page,
                "page_size": page_size,
                "total_pages": (total + page_size - 1) // page_size,
            }
    finally:
        connection.close()



def get_patient_history(patient_id):
    connection = get_db_connection()
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                SELECT id, patient_id, name, mobile
                FROM public.patients WHERE id = %s
            """, (patient_id,))
            patient = cursor.fetchone()
            if not patient:
                raise HTTPException(status_code=404, detail="Patient not found.")
            cursor.execute("""
                SELECT
                    pa.id, pa.receipt_number, pa.amount, pa.payment_method,
                    pa.reference_number, pa.notes, pa.collected_at,
                    pa.collected_by, u.full_name AS collected_by_name,
                    pa.amount
                    - COALESCE(SUM(t.amount) FILTER (
                        WHERE t.source_account = 'GENERAL_ADVANCE'
                    ), 0)
                    + COALESCE(SUM(t.amount) FILTER (
                        WHERE t.destination_account = 'GENERAL_ADVANCE'
                    ), 0) AS available_balance
                FROM public.patient_advances pa
                LEFT JOIN public.patient_advance_transactions t ON t.advance_id = pa.id
                LEFT JOIN public.users u ON u.id = pa.collected_by
                WHERE pa.patient_id = %s
                GROUP BY pa.id, u.full_name
                ORDER BY pa.collected_at DESC, pa.id DESC
            """, (patient_id,))
            advances = [serialize_row(dict(row)) for row in cursor.fetchall()]
            cursor.execute("""
                SELECT t.id, t.transaction_number, t.transaction_type, t.amount, t.source_account,
                       t.destination_account, t.created_at, t.notes,
                       pa.receipt_number, b.bill_number, b.bill_type,
                       b.op_number, b.ip_number, u.full_name AS created_by_name
                FROM public.patient_advance_transactions t
                JOIN public.patient_advances pa ON pa.id = t.advance_id
                JOIN public.patients p ON p.id = pa.patient_id
                LEFT JOIN public.bills b ON b.id = t.bill_id
                LEFT JOIN public.users u ON u.id = t.created_by
                WHERE p.id = %s
                ORDER BY t.created_at DESC, t.id DESC
            """, (patient_id,))
            transactions = [serialize_row(dict(row)) for row in cursor.fetchall()]
            balance = get_patient_balance(patient_id)
            return {
                "patient": serialize_row(dict(patient)),
                "advances": advances,
                "transactions": transactions,
                "balance": balance,
            }
    finally:
        connection.close()



def list_patient_ip_bills(patient_id):
    connection = get_db_connection()
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                SELECT
                    b.id,
                    b.bill_number,
                    b.ip_number,
                    b.total_amount,
                    b.admission_date,
                    b.discharge_date,
                    GREATEST(
                        COALESCE(pay.gross_paid, 0)
                        - COALESCE(ref.total_refunded, 0)
                        - COALESCE(b.total_amount, 0),
                        0
                    ) + GREATEST(COALESCE(ipd.balance, 0), 0)
                      AS deposit_balance,
                    GREATEST(
                        COALESCE(b.total_amount, 0)
                        - COALESCE(pay.gross_paid, 0)
                        - COALESCE((
                            SELECT SUM(CASE
                                WHEN t.transaction_type = 'IP_DEPOSIT_USED' THEN t.amount
                                WHEN t.transaction_type = 'REVERSAL'
                                     AND t.source_account = 'BILL'
                                     AND t.destination_account = 'IP_DEPOSIT' THEN -t.amount
                                ELSE 0 END)
                            FROM public.patient_advance_transactions t
                            WHERE t.bill_id = b.id
                              AND t.transaction_type IN ('IP_DEPOSIT_USED', 'REVERSAL')
                        ), 0),
                        0
                    ) AS outstanding_amount
                FROM public.bills b
                LEFT JOIN (
                    SELECT bill_id, SUM(COALESCE(bill_applied_amount, amount)) AS gross_paid
                    FROM public.bill_payments
                    GROUP BY bill_id
                ) pay ON pay.bill_id = b.id
                LEFT JOIN (
                    SELECT bill_id, SUM(refund_amount) AS total_refunded
                    FROM public.payment_refunds
                    GROUP BY bill_id
                ) ref ON ref.bill_id = b.id
                LEFT JOIN (
                    SELECT
                        bill_id,
                        COALESCE(SUM(amount) FILTER (
                            WHERE destination_account = 'IP_DEPOSIT'
                        ), 0)
                        - COALESCE(SUM(amount) FILTER (
                            WHERE source_account = 'IP_DEPOSIT'
                        ), 0) AS balance
                    FROM public.patient_advance_transactions
                    WHERE bill_id IS NOT NULL
                    GROUP BY bill_id
                ) ipd ON ipd.bill_id = b.id
                WHERE b.patient_db_id = %s AND b.bill_type = 'IP'
                ORDER BY b.created_at DESC, b.id DESC
            """, (patient_id,))
            return {"items": [serialize_row(dict(row)) for row in cursor.fetchall()]}
    finally:
        connection.close()


def list_advance_refunds(page=1, page_size=10, search=None, refund_method=None,
                        date_from=None, date_to=None):
    connection = get_db_connection()
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            conditions = ["t.transaction_type = 'ADVANCE_REFUND'"]
            params = []
            if search:
                term = f"%{search.strip()}%"
                conditions.append("(p.name ILIKE %s OR p.patient_id ILIKE %s OR pa.receipt_number ILIKE %s OR t.refund_method ILIKE %s OR t.refund_reason ILIKE %s OR t.notes ILIKE %s)")
                params.extend([term, term, term, term, term, term])
            if date_from:
                conditions.append("t.created_at >= %s::date")
                params.append(date_from)
            if date_to:
                conditions.append("t.created_at < (%s::date + INTERVAL '1 day')")
                params.append(date_to)
            if refund_method:
                conditions.append("""(
                    LOWER(t.refund_method) = LOWER(%s)
                    OR (t.refund_method IS NULL AND t.notes ILIKE %s)
                )""")
                params.extend([refund_method, f"Refund Method: {refund_method}%"])
            where = " AND ".join(conditions)
            cursor.execute(f"""
                SELECT COUNT(*) AS total, COALESCE(SUM(t.amount), 0) AS total_refunded
                FROM public.patient_advance_transactions t
                JOIN public.patient_advances pa ON pa.id = t.advance_id
                JOIN public.patients p ON p.id = pa.patient_id
                WHERE {where}
            """, params)
            summary = dict(cursor.fetchone())
            offset = (page - 1) * page_size
            cursor.execute(f"""
                SELECT t.id AS transaction_id, t.transaction_number, t.advance_id, t.amount, t.reference_number,
                       t.refund_method, t.refund_reason, t.notes, t.created_at,
                       pa.receipt_number,
                       p.id AS patient_id, p.patient_id AS patient_uhid,
                       p.name AS patient_name, p.mobile,
                       u.full_name AS recorded_by
                FROM public.patient_advance_transactions t
                JOIN public.patient_advances pa ON pa.id = t.advance_id
                JOIN public.patients p ON p.id = pa.patient_id
                LEFT JOIN public.users u ON u.id = t.created_by
                WHERE {where}
                ORDER BY t.created_at DESC, t.id DESC
                LIMIT %s OFFSET %s
            """, params + [page_size, offset])
            items = [serialize_row(dict(row)) for row in cursor.fetchall()]
            return {"items": items, "total": int(summary["total"]),
                    "summary": {"total_refunds": int(summary["total"]),
                                "total_refunded_amount": float(summary["total_refunded"])}}
    finally:
        connection.close()


def get_advance_refund(transaction_id):
    connection = get_db_connection()
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                SELECT t.id AS transaction_id, t.transaction_number, t.advance_id, t.transaction_type,
                       t.amount, t.reference_number, t.refund_method, t.refund_reason,
                       t.notes, t.created_at,
                       t.source_account, t.destination_account,
                       pa.receipt_number, pa.amount AS advance_amount,
                       pa.payment_method AS advance_payment_method,
                       p.id AS patient_id, p.patient_id AS patient_uhid,
                       p.name AS patient_name, p.mobile,
                       u.full_name AS recorded_by
                FROM public.patient_advance_transactions t
                JOIN public.patient_advances pa ON pa.id = t.advance_id
                JOIN public.patients p ON p.id = pa.patient_id
                LEFT JOIN public.users u ON u.id = t.created_by
                WHERE t.id = %s AND t.transaction_type = 'ADVANCE_REFUND'
            """, (transaction_id,))
            row = cursor.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Advance refund not found.")
            return serialize_row(dict(row))
    finally:
        connection.close()
