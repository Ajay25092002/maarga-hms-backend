
from datetime import date
from typing import Optional

import psycopg2
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Path,
    Query,
    status,
)
from psycopg2.extras import RealDictCursor

from Router.Login import get_current_user
from Schemas.billing_schema import RecordPaymentRequest
from Services.payment_pdf_service import generate_payment_receipt_pdf
from Services.payment_service import record_payment_service
from Utils.billing_helpers import get_db_connection, serialize_row


router = APIRouter(
    prefix="/api/payments",
    tags=["Payments and Receipts"],
)


def _receipt_notes_without_system_allocation_notes(notes):
    if not notes:
        return notes
    system_prefixes = (
        "Additional advance transferred to IP deposit:",
        "Automatically applied from IP deposit",
    )
    kept = [
        line for line in str(notes).splitlines()
        if not line.strip().startswith(system_prefixes)
    ]
    cleaned = "\\n".join(kept).strip()
    return cleaned or None


# -------------------------------------------------------------------
# Get payment collectors
# GET /api/payments/collectors
# -------------------------------------------------------------------

@router.get("/collectors")
def list_payment_collectors():
    """Return active staff members for the Collected By filter."""
    connection = None

    try:
        connection = get_db_connection()

        with connection.cursor(
            cursor_factory=RealDictCursor
        ) as cursor:
            cursor.execute(
                """
                SELECT
                    id,
                    full_name
                FROM public.users
                WHERE is_active = TRUE
                ORDER BY full_name ASC
                """
            )

            return {
                "items": [
                    dict(row)
                    for row in cursor.fetchall()
                ]
            }

    except psycopg2.Error:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to retrieve payment collectors.",
        )

    finally:
        if connection is not None:
            connection.close()


# -------------------------------------------------------------------
# Get payment receipt PDF
# GET /api/payments/{payment_id}/receipt-pdf
# -------------------------------------------------------------------

@router.get("/{payment_id}/receipt-pdf")
def get_payment_receipt_pdf(
    payment_id: int = Path(gt=0),
):
    """Return a printable PDF for a recorded payment."""
    return generate_payment_receipt_pdf(payment_id)


# -------------------------------------------------------------------
# List payments
# GET /api/payments
# -------------------------------------------------------------------

@router.get("")
def list_payments(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    search: Optional[str] = Query(default=None, max_length=100),
    payment_method: Optional[str] = Query(default=None, max_length=50),
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    bill_type: Optional[str] = Query(
        default=None,
        pattern="^(OP|IP)$",
    ),
    created_by: Optional[int] = Query(default=None, gt=0),
):
    """List payments with optional staff, date, and payment filters."""

    if date_from and date_to and date_from > date_to:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="date_from cannot be later than date_to.",
        )

    connection = None

    try:
        connection = get_db_connection()

        # Historical rows created by the old auto-deposit implementation were
        # internal adjustments, not patient receipts. Keep them in the database
        # for audit, but exclude them from Payments & Receipts.
        where = ["LOWER(BTRIM(bp.payment_method)) <> 'ip deposit'"]
        params = []

        # Search by patient, bill, receipt, or reference.
        if search and search.strip():
            where.append(
                """
                (
                    bp.receipt_number ILIKE %s
                    OR p.patient_id ILIKE %s
                    OR p.name ILIKE %s
                    OR b.bill_number ILIKE %s
                    OR COALESCE(b.op_number, '') ILIKE %s
                    OR COALESCE(b.ip_number, '') ILIKE %s
                    OR COALESCE(bp.reference_number, '') ILIKE %s
                    OR CAST(bp.id AS TEXT) ILIKE %s
                )
                """
            )

            term = f"%{search.strip()}%"
            params.extend([term] * 8)

        if payment_method:
            where.append("bp.payment_method = %s")
            params.append(payment_method)

        if date_from:
            where.append("bp.payment_date >= %s")
            params.append(date_from)

        if date_to:
            where.append(
                "bp.payment_date < (%s::date + INTERVAL '1 day')"
            )
            params.append(date_to)

        if bill_type:
            where.append("b.bill_type = %s")
            params.append(bill_type)

        # Filter by the user who recorded the payment.
        if created_by is not None:
            where.append("bp.created_by = %s")
            params.append(created_by)

        where_sql = (
            "WHERE " + " AND ".join(where)
            if where
            else ""
        )

        with connection.cursor(
            cursor_factory=RealDictCursor
        ) as cursor:

            # Aggregate every record matching the active filters. This is
            # intentionally separate from the paginated table query so KPIs
            # never represent only the current page.
            cursor.execute(
                f"""
                SELECT
                    COUNT(*) AS transaction_count,
                    COALESCE(SUM(bp.amount), 0) AS total_bill_payments,
                    COALESCE(SUM(bp.amount) FILTER (
                        WHERE LOWER(BTRIM(bp.payment_method)) = 'cash'
                    ), 0) AS cash_collections,
                    COALESCE(SUM(bp.amount) FILTER (
                        WHERE LOWER(BTRIM(bp.payment_method))
                            NOT IN ('cash', 'advance', 'ip deposit')
                    ), 0) AS non_cash_collections,
                    COALESCE(SUM(bp.amount) FILTER (
                        WHERE LOWER(BTRIM(bp.payment_method)) = 'advance'
                    ), 0) AS advance_applied
                FROM public.bill_payments bp
                JOIN public.bills b ON b.id = bp.bill_id
                JOIN public.patients p ON p.id = b.patient_db_id
                {where_sql}
                """,
                tuple(params),
            )
            summary_row = dict(cursor.fetchone())

            # Count matching payment records.
            cursor.execute(
                f"""
                SELECT COUNT(*) AS total
                FROM public.bill_payments bp
                JOIN public.bills b
                    ON b.id = bp.bill_id
                JOIN public.patients p
                    ON p.id = b.patient_db_id
                {where_sql}
                """,
                tuple(params),
            )

            total = cursor.fetchone()["total"]

            offset = (page - 1) * page_size

            # Fetch payments with creator names and bill balances.
            cursor.execute(
                f"""
                SELECT
                    bp.id,
                    bp.receipt_number,
                    bp.bill_id,
                    bp.amount,
                    bp.payment_date,
                    bp.payment_method,
                    bp.reference_number,
                    bp.notes,
                    bp.created_at,
                    bp.created_by,
                    u.full_name AS created_by_name,

                    b.bill_number,
                    b.bill_type,
                    b.op_number,
                    b.ip_number,
                    b.total_amount AS bill_total,

                    p.patient_id,
                    p.name AS patient_name,
                    p.mobile AS patient_mobile,

                    COALESCE((
                        SELECT SUM(COALESCE(bp2.bill_applied_amount, bp2.amount))
                        FROM public.bill_payments bp2
                        WHERE bp2.bill_id = b.id
                    ), 0) + COALESCE((
                        SELECT SUM(t.amount) FROM public.patient_advance_transactions t
                        WHERE t.bill_id = b.id AND t.transaction_type = 'IP_DEPOSIT_USED'
                    ), 0) - COALESCE((
                        SELECT SUM(r.amount)
                        FROM public.patient_advance_transactions r
                        JOIN public.patient_advance_transactions original
                          ON original.id = r.related_transaction_id
                        WHERE original.bill_id = b.id
                          AND original.transaction_type = 'IP_DEPOSIT_USED'
                          AND r.transaction_type = 'REVERSAL'
                          AND r.source_account = 'BILL'
                          AND r.destination_account = 'IP_DEPOSIT'
                    ), 0) AS bill_amount_paid,

                    COALESCE((
                        SELECT SUM(pr2.refund_amount)
                        FROM public.payment_refunds pr2
                        WHERE pr2.bill_id = b.id
                    ), 0) AS bill_total_refunded,

                    GREATEST(
                        COALESCE((
                            SELECT SUM(COALESCE(bp3.bill_applied_amount, bp3.amount))
                            FROM public.bill_payments bp3 WHERE bp3.bill_id = b.id
                        ), 0)
                        + COALESCE((
                            SELECT SUM(t.amount) FROM public.patient_advance_transactions t
                            WHERE t.bill_id = b.id AND t.transaction_type = 'IP_DEPOSIT_USED'
                        ), 0)
                        - COALESCE((
                            SELECT SUM(r.amount)
                            FROM public.patient_advance_transactions r
                            JOIN public.patient_advance_transactions original
                              ON original.id = r.related_transaction_id
                            WHERE original.bill_id = b.id
                              AND original.transaction_type = 'IP_DEPOSIT_USED'
                              AND r.transaction_type = 'REVERSAL'
                              AND r.source_account = 'BILL'
                              AND r.destination_account = 'IP_DEPOSIT'
                        ), 0)
                        - COALESCE((
                            SELECT SUM(pr3.refund_amount)
                            FROM public.payment_refunds pr3 WHERE pr3.bill_id = b.id
                        ), 0),
                        0
                    ) AS bill_net_paid,

                    GREATEST(
                        b.total_amount - COALESCE((
                            SELECT SUM(COALESCE(bp6.bill_applied_amount, bp6.amount))
                            FROM public.bill_payments bp6
                            WHERE bp6.bill_id = b.id
                        ), 0)
                        - COALESCE((
                            SELECT SUM(t.amount) FROM public.patient_advance_transactions t
                            WHERE t.bill_id = b.id AND t.transaction_type = 'IP_DEPOSIT_USED'
                        ), 0)
                        + COALESCE((
                            SELECT SUM(r.amount)
                            FROM public.patient_advance_transactions r
                            JOIN public.patient_advance_transactions original
                              ON original.id = r.related_transaction_id
                            WHERE original.bill_id = b.id
                              AND original.transaction_type = 'IP_DEPOSIT_USED'
                              AND r.transaction_type = 'REVERSAL'
                              AND r.source_account = 'BILL'
                              AND r.destination_account = 'IP_DEPOSIT'
                        ), 0),
                        0
                    ) AS bill_outstanding_amount

                FROM public.bill_payments bp
                JOIN public.bills b
                    ON b.id = bp.bill_id
                JOIN public.patients p
                    ON p.id = b.patient_db_id
                LEFT JOIN public.users u
                    ON u.id = bp.created_by

                {where_sql}

                ORDER BY bp.payment_date DESC, bp.id DESC
                LIMIT %s OFFSET %s
                """,
                tuple(params + [page_size, offset]),
            )

            rows = [
                serialize_row(dict(row))
                for row in cursor.fetchall()
            ]

        return {
            "items": rows,
            "summary": {
                "total_bill_payments": float(summary_row["total_bill_payments"] or 0),
                "cash_collections": float(summary_row["cash_collections"] or 0),
                "non_cash_collections": float(summary_row["non_cash_collections"] or 0),
                "advance_applied": float(summary_row["advance_applied"] or 0),
                "transaction_count": int(summary_row["transaction_count"] or 0),
            },
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": (
                    total + page_size - 1
                ) // page_size,
            },
        }

    except HTTPException:
        raise

    except psycopg2.Error:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to retrieve payments.",
        )

    finally:
        if connection is not None:
            connection.close()


# -------------------------------------------------------------------
# Create payment
# POST /api/payments/bills/{bill_id}
# -------------------------------------------------------------------

@router.post(
    "/bills/{bill_id}",
    status_code=status.HTTP_201_CREATED,
)
def create_payment(
    payload: RecordPaymentRequest,
    bill_id: int = Path(gt=0),
    current_user: dict = Depends(get_current_user),
):
    """Record a payment using the authenticated user's ID."""

    authenticated_user = current_user["user"]
    created_by = authenticated_user["id"]

    if payload.payment_method in {"Advance", "IP Deposit"}:
        permissions = authenticated_user.get("permissions") or {}
        if permissions.get("advances.apply") is not True:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to apply patient advances.",
            )

    return record_payment_service(
        bill_id=bill_id,
        payload=payload,
        created_by=created_by,
    )


# -------------------------------------------------------------------
# Get payment details
# GET /api/payments/{payment_id}
# -------------------------------------------------------------------

@router.get("/{payment_id}")
def get_payment(
    payment_id: int = Path(gt=0),
):
    """Get one payment with creator, bill, and patient details."""
    connection = None

    try:
        connection = get_db_connection()

        with connection.cursor(
            cursor_factory=RealDictCursor
        ) as cursor:
            cursor.execute(
                """
                SELECT
                    bp.id,
                    bp.receipt_number,
                    bp.bill_id,
                    bp.amount,
                    bp.payment_date,
                    bp.payment_method,
                    bp.reference_number,
                    bp.notes,
                    bp.created_at,
                    bp.created_by,
                    u.full_name AS created_by_name,

                    b.bill_number,
                    b.bill_type,
                    b.op_number,
                    b.ip_number,
                    b.total_amount AS bill_total,

                    p.patient_id,
                    p.name AS patient_name,
                    p.mobile AS patient_mobile,

                    COALESCE((
                        SELECT SUM(COALESCE(bp2.bill_applied_amount, bp2.amount))
                        FROM public.bill_payments bp2
                        WHERE bp2.bill_id = b.id
                    ), 0) + COALESCE((
                        SELECT SUM(t.amount) FROM public.patient_advance_transactions t
                        WHERE t.bill_id = b.id AND t.transaction_type = 'IP_DEPOSIT_USED'
                    ), 0) - COALESCE((
                        SELECT SUM(r.amount)
                        FROM public.patient_advance_transactions r
                        JOIN public.patient_advance_transactions original
                          ON original.id = r.related_transaction_id
                        WHERE original.bill_id = b.id
                          AND original.transaction_type = 'IP_DEPOSIT_USED'
                          AND r.transaction_type = 'REVERSAL'
                          AND r.source_account = 'BILL'
                          AND r.destination_account = 'IP_DEPOSIT'
                    ), 0) AS bill_amount_paid,

                    COALESCE((
                        SELECT SUM(pr2.refund_amount)
                        FROM public.payment_refunds pr2
                        WHERE pr2.bill_id = b.id
                    ), 0) AS bill_total_refunded,

                    GREATEST(
                        COALESCE((
                            SELECT SUM(COALESCE(bp3.bill_applied_amount, bp3.amount))
                            FROM public.bill_payments bp3 WHERE bp3.bill_id = b.id
                        ), 0)
                        + COALESCE((
                            SELECT SUM(t.amount) FROM public.patient_advance_transactions t
                            WHERE t.bill_id = b.id AND t.transaction_type = 'IP_DEPOSIT_USED'
                        ), 0)
                        - COALESCE((
                            SELECT SUM(r.amount)
                            FROM public.patient_advance_transactions r
                            JOIN public.patient_advance_transactions original
                              ON original.id = r.related_transaction_id
                            WHERE original.bill_id = b.id
                              AND original.transaction_type = 'IP_DEPOSIT_USED'
                              AND r.transaction_type = 'REVERSAL'
                              AND r.source_account = 'BILL'
                              AND r.destination_account = 'IP_DEPOSIT'
                        ), 0)
                        - COALESCE((
                            SELECT SUM(pr3.refund_amount)
                            FROM public.payment_refunds pr3 WHERE pr3.bill_id = b.id
                        ), 0),
                        0
                    ) AS bill_net_paid,

                    GREATEST(
                        b.total_amount - COALESCE((
                            SELECT SUM(COALESCE(bp6.bill_applied_amount, bp6.amount))
                            FROM public.bill_payments bp6
                            WHERE bp6.bill_id = b.id
                        ), 0)
                        - COALESCE((
                            SELECT SUM(t.amount) FROM public.patient_advance_transactions t
                            WHERE t.bill_id = b.id AND t.transaction_type = 'IP_DEPOSIT_USED'
                        ), 0)
                        + COALESCE((
                            SELECT SUM(r.amount)
                            FROM public.patient_advance_transactions r
                            JOIN public.patient_advance_transactions original
                              ON original.id = r.related_transaction_id
                            WHERE original.bill_id = b.id
                              AND original.transaction_type = 'IP_DEPOSIT_USED'
                              AND r.transaction_type = 'REVERSAL'
                              AND r.source_account = 'BILL'
                              AND r.destination_account = 'IP_DEPOSIT'
                        ), 0),
                        0
                    ) AS bill_outstanding_amount

                FROM public.bill_payments bp
                JOIN public.bills b
                    ON b.id = bp.bill_id
                JOIN public.patients p
                    ON p.id = b.patient_db_id
                LEFT JOIN public.users u
                    ON u.id = bp.created_by
                WHERE bp.id = %s
                  AND LOWER(BTRIM(bp.payment_method)) <> 'ip deposit'
                """,
                (payment_id,),
            )

            row = cursor.fetchone()

            if row is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Payment not found.",
                )

            payment = serialize_row(dict(row))
            payment["notes"] = _receipt_notes_without_system_allocation_notes(payment.get("notes"))
            return payment

    except HTTPException:
        raise

    except psycopg2.Error:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to retrieve payment.",
        )

    finally:
        if connection is not None:
            connection.close()
