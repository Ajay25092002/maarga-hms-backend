import csv
import io
import psycopg2
from fastapi import HTTPException
from psycopg2.extras import RealDictCursor
from psycopg2 import sql

from Core.logger import get_logger
from Utils.billing_helpers import (
    BILL_FROM_SQL,
    build_bill_filters,
    ensure_payment_table,
    get_bill_items,
    get_db_connection,
    serialize_row,
)

logger = get_logger(__name__)


# Shared financial formulas for OP and IP billing:
# gross_paid      = original payments received
# total_refunded  = refunds recorded against the bill
# net_paid        = gross_paid - total_refunded
# outstanding     = total_amount - gross_paid (refunds do not reopen a bill)
# deposit_balance = cash overpayment + unspent advance-ledger IP deposit (IP bills only)
GROSS_PAID_SQL = "COALESCE(payments.amount_paid, 0)"
TOTAL_REFUNDED_SQL = "COALESCE(refunds.total_refunds, 0)"
NET_PAID_SQL = f"({GROSS_PAID_SQL} - {TOTAL_REFUNDED_SQL})"
OUTSTANDING_SQL = f"GREATEST(COALESCE(b.total_amount, 0) - {GROSS_PAID_SQL}, 0)"
DEPOSIT_BALANCE_SQL = (
    f"GREATEST({NET_PAID_SQL} - COALESCE(b.total_amount, 0), 0) "
    "+ GREATEST(COALESCE(ip_deposit_ledger.balance, 0), 0)"
)


def list_bills_service(
    page,
    page_size,
    search,
    bill_type,
    status_filter,
    date_filter,
    date_from,
    date_to,
    billed_by=None,
):
    connection = None

    try:
        connection = get_db_connection()

        with connection:
            with connection.cursor(
                cursor_factory=RealDictCursor
            ) as cursor:
                ensure_payment_table(cursor)

                where_clause, parameters = build_bill_filters(
                    search,
                    bill_type,
                    status_filter,
                    date_filter,
                    date_from,
                    date_to,
                    billed_by=billed_by,
                )

                # Count matching bills. BILL_FROM_SQL joins only aggregate
                # subqueries, so each bill remains one row.
                cursor.execute(
                    f"""
                    SELECT COUNT(*) AS total
                    {BILL_FROM_SQL}
                    {where_clause}
                    """,
                    tuple(parameters),
                )
                total = cursor.fetchone()["total"]

                # Outstanding is based on gross payments; refunds are reported separately.
                cursor.execute(
                    f"""
                    SELECT
                        COALESCE(
                            SUM(b.total_amount),
                            0
                        ) AS billed,

                        COALESCE(
                            SUM(LEAST({GROSS_PAID_SQL}, GREATEST(b.total_amount, 0))),
                            0
                        ) AS received,

                        COALESCE(
                            SUM({OUTSTANDING_SQL}),
                            0
                        ) AS outstanding,
                        COALESCE(
                            SUM(COALESCE(refunds.total_refunds, 0)),
                            0
                        ) AS refunded
                    {BILL_FROM_SQL}
                    {where_clause}
                    """,
                    tuple(parameters),
                )
                summary = serialize_row(dict(cursor.fetchone()))

                offset = (page - 1) * page_size

                # Paginated bills with payment/refund-aware financial values.
                cursor.execute(
                    f"""
                    SELECT
                        b.id,
                        b.bill_number,
                        b.bill_type,
                        b.created_by,
                        bill_creator.full_name AS created_by_name,
                        b.op_number,
                        b.ip_number,

                        b.patient_db_id,
                        p.patient_id,
                        p.name AS patient_name,
                        p.mobile,
                        p.address,

                        b.bill_date,
                        b.department,

                        b.room_type_id,
                        b.room_type_name,

                        b.doctor_id,
                        b.doctor_name,

                        b.psychologist_id,
                        b.psychologist_name,

                        b.admission_date,
                        b.discharge_date,
                        b.bed_number,
                        b.rate_category,
                        b.sponsor_id,
                        b.sponsor_name_snapshot,

                        b.subtotal,
                        b.discount_amount,
                        b.total_amount,

                        COALESCE(payments.amount_paid, 0)
                            AS total_payments,

                        COALESCE(refunds.total_refunds, 0)
                            AS total_refunds,

                        {NET_PAID_SQL} AS amount_paid,

                        {OUTSTANDING_SQL} AS outstanding_amount,

                        COALESCE(ip_deposit_ledger.balance, 0) AS ledger_deposit_balance,

                        CASE WHEN b.bill_type = 'IP' THEN
                            {DEPOSIT_BALANCE_SQL}
                        ELSE 0 END AS deposit_balance,

                        CASE
                            WHEN COALESCE(b.total_amount, 0) <= 0
                                THEN 'Paid'
                            WHEN {GROSS_PAID_SQL} >= COALESCE(b.total_amount, 0)
                                THEN 'Paid'
                            WHEN {GROSS_PAID_SQL} > 0
                                THEN 'Partially Paid'
                            ELSE 'Unpaid'
                        END AS payment_status,
                        CASE
                            WHEN COALESCE(refunds.total_refunds, 0) <= 0 THEN 'Not Refunded'
                            WHEN COALESCE(refunds.total_refunds, 0) >= COALESCE(payments.amount_paid, 0) THEN 'Fully Refunded'
                            ELSE 'Partially Refunded'
                        END AS refund_status,

                        b.created_at,
                        b.updated_by,
                        b.updated_at,
                        updater.full_name AS updated_by_name
                    {BILL_FROM_SQL}
              
                    {where_clause}
                    ORDER BY b.bill_date DESC, b.id DESC
                    LIMIT %s OFFSET %s
                    """,
                    tuple(parameters + [page_size, offset]),
                )

                bills = [
                    serialize_row(dict(row))
                    for row in cursor.fetchall()
                ]

                return {
                    "items": bills,
                    "pagination": {
                        "page": page,
                        "page_size": page_size,
                        "total": total,
                        "total_pages": (
                            (total + page_size - 1) // page_size
                            if page_size > 0
                            else 0
                        ),
                    },
                    "summary": summary,
                }

    except HTTPException:
        raise

    except psycopg2.Error:
        logger.exception("Database error while listing bills.")
        raise HTTPException(
            status_code=500,
            detail="Unable to retrieve bills.",
        )

    except Exception:
        logger.exception("Unexpected error while listing bills.")
        raise HTTPException(
            status_code=500,
            detail=(
                "An unexpected error occurred while retrieving bills."
            ),
        )

    finally:
        if connection is not None:
            connection.close()


def list_bill_creators_service():
    """Return users who have created at least one bill for the creator filter."""
    connection = None
    try:
        connection = get_db_connection()
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("""
                    SELECT DISTINCT u.id, u.full_name
                    FROM public.users u
                    JOIN public.bills b ON b.created_by = u.id
                    WHERE u.full_name IS NOT NULL
                    ORDER BY u.full_name ASC, u.id ASC
                """)
                return [
                    {"id": row["id"], "full_name": row["full_name"]}
                    for row in cursor.fetchall()
                ]
    except psycopg2.Error:
        logger.exception("Database error listing bill creators.")
        raise HTTPException(status_code=500, detail="Unable to retrieve bill creators.")
    finally:
        if connection is not None:
            connection.close()



def _get_ip_room_history(cursor, bill: dict) -> list[dict]:
    """Read the canonical room/bed timeline for an inpatient bill.

    The schema is defined by Services.ip_room_history_service; query that table
    directly rather than probing guessed table names and column layouts.
    """
    if str(bill.get("bill_type") or "").upper() != "IP":
        return []

    cursor.execute(
        """
        SELECT
            h.id,
            h.bill_id,
            h.room_type_id,
            h.room_type_name,
            h.bed_number,
            h.start_at AS start_date,
            h.end_at AS end_date,
            h.changed_by,
            h.change_reason,
            h.created_at
        FROM public.ip_room_history AS h
        WHERE h.bill_id = %s
        ORDER BY h.start_at ASC, h.id ASC
        """,
        (bill.get("id"),),
    )
    return [serialize_row(dict(row)) for row in cursor.fetchall()]



def get_bill_service(bill_id: int):
    connection = None

    try:
        connection = get_db_connection()

        with connection:
            with connection.cursor(
                cursor_factory=RealDictCursor
            ) as cursor:
                ensure_payment_table(cursor)

                # Retrieve bill details and payment/refund-aware totals.
                cursor.execute(
                    f"""
                    SELECT
                        b.*,
                        bill_creator.full_name AS created_by_name,
                        updater.full_name AS updated_by_name,
                        p.patient_id,
                        p.name AS patient_name,
                        p.mobile,
                        p.email,
                        p.address,
                        p.gender,
                        p.date_of_birth,

                        COALESCE(payments.amount_paid, 0)
                            AS total_payments,

                        COALESCE(refunds.total_refunds, 0)
                            AS total_refunds,

                        {NET_PAID_SQL} AS amount_paid,

                        {OUTSTANDING_SQL} AS outstanding_amount,

                        COALESCE(ip_deposit_ledger.balance, 0) AS ledger_deposit_balance,

                        CASE WHEN b.bill_type = 'IP' THEN
                            {DEPOSIT_BALANCE_SQL}
                        ELSE 0 END AS deposit_balance,

                        CASE
                            WHEN COALESCE(b.total_amount, 0) <= 0
                                THEN 'Paid'
                            WHEN {GROSS_PAID_SQL} >= COALESCE(b.total_amount, 0)
                                THEN 'Paid'
                            WHEN {GROSS_PAID_SQL} > 0
                                THEN 'Partially Paid'
                            ELSE 'Unpaid'
                        END AS payment_status,
                        CASE
                            WHEN COALESCE(refunds.total_refunds, 0) <= 0 THEN 'Not Refunded'
                            WHEN COALESCE(refunds.total_refunds, 0) >= COALESCE(payments.amount_paid, 0) THEN 'Fully Refunded'
                            ELSE 'Partially Refunded'
                        END AS refund_status
                    {BILL_FROM_SQL}
                    WHERE b.id = %s
                    """,
                    (bill_id,),
                )

                bill = cursor.fetchone()

                if bill is None:
                    raise HTTPException(
                        status_code=404,
                        detail="Bill not found.",
                    )

                result = serialize_row(dict(bill))

                # Bill items and original payment records remain unchanged.
                result["items"] = get_bill_items(cursor, bill_id)
                result["room_history"] = _get_ip_room_history(cursor, result)

                cursor.execute(
                    """
                    SELECT
                        id,
                        receipt_number,
                        bill_id,
                        amount,
                        COALESCE(bill_applied_amount, amount) AS bill_applied_amount,
                        COALESCE(deposit_transferred_amount, 0) AS deposit_transferred_amount,
                        payment_date,
                        payment_method,
                        reference_number,
                        notes,
                        created_at
                    FROM public.bill_payments
                    WHERE bill_id = %s
                    ORDER BY payment_date DESC, id DESC
                    """,
                    (bill_id,),
                )
                result["payments"] = [
                    serialize_row(dict(row))
                    for row in cursor.fetchall()
                ]
                result["has_payments"] = len(result["payments"]) > 0

                # Refunds are separate bill-level transactions.
                cursor.execute(
                    """
                    SELECT id, refund_number, bill_id, refund_amount,
                           refund_method, reason, notes, created_by, created_at
                    FROM public.payment_refunds
                    WHERE bill_id = %s
                    ORDER BY created_at DESC, id DESC
                    """,
                    (bill_id,),
                )
                result["refunds"] = [
                    serialize_row(dict(row))
                    for row in cursor.fetchall()
                ]

                # Current financial state is derived from the payment and refund
                # ledger; no duplicate deposit column is stored on bills.
                cursor.execute(
                    """
                    SELECT
                        COALESCE((SELECT SUM(COALESCE(bill_applied_amount, amount)) FROM public.bill_payments WHERE bill_id = %s), 0)
                        + COALESCE((SELECT SUM(CASE
                            WHEN transaction_type = 'IP_DEPOSIT_USED' THEN amount
                            WHEN transaction_type = 'REVERSAL'
                                 AND source_account = 'BILL'
                                 AND destination_account = 'IP_DEPOSIT' THEN -amount
                            ELSE 0 END)
                            FROM public.patient_advance_transactions
                            WHERE bill_id = %s AND transaction_type IN ('IP_DEPOSIT_USED', 'REVERSAL')), 0)
                            AS total_payments,
                        COALESCE((SELECT SUM(refund_amount) FROM public.payment_refunds WHERE bill_id = %s), 0) AS total_refunds
                    """,
                    (bill_id, bill_id, bill_id),
                )
                financials = cursor.fetchone()
                gross_paid = float(financials["total_payments"] or 0)
                refunded = float(financials["total_refunds"] or 0)
                net_paid = max(0.0, gross_paid - refunded)
                total_amount = float(result.get("total_amount") or 0)
                result["total_payments"] = gross_paid
                result["total_refunds"] = refunded
                result["amount_paid"] = net_paid
                result["net_paid"] = net_paid
                # Refunds reduce net paid, but do not reopen a paid bill.
                result["outstanding_amount"] = max(0.0, total_amount - gross_paid)
                result["payment_status"] = (
                    "Paid" if total_amount <= 0 or gross_paid >= total_amount
                    else "Partially Paid" if gross_paid > 0
                    else "Unpaid"
                )
                result["refund_status"] = (
                    "Not Refunded" if refunded <= 0
                    else "Fully Refunded" if refunded >= gross_paid
                    else "Partially Refunded"
                )
                # Keep the deposit balance returned by the same BILL_FROM_SQL
                # calculation used by the IP Bills listing and CSV export.
                # Recomputing it here from payment totals alone caused the bill
                # details page to lose advance-to-IP-deposit ledger movements.
                result["deposit_balance"] = (
                    float(result.get("deposit_balance") or 0)
                    if str(result.get("bill_type", "")).upper() == "IP"
                    else 0.0
                )

                return result

    except HTTPException:
        raise

    except psycopg2.Error:
        logger.exception(
            "Database error retrieving bill %s.",
            bill_id,
        )
        raise HTTPException(
            status_code=500,
            detail="Unable to retrieve the bill.",
        )

    except Exception:
        logger.exception(
            "Unexpected error retrieving bill %s.",
            bill_id,
        )
        raise HTTPException(
            status_code=500,
            detail=(
                "An unexpected error occurred while retrieving the bill."
            ),
        )

    finally:
        if connection is not None:
            connection.close()


def stream_bills_csv(
    bill_type,
    search=None,
    status_filter=None,
    date_filter=None,
    date_from=None,
    date_to=None,
    billed_by=None,
):
    """
    Stream every bill matching the billing-list filters as CSV.

    Uses a named PostgreSQL cursor and fetchmany(1000), so exporting a
    large result set does not load the complete dataset into application
    memory. The filter builder is shared with the paginated bill list.
    """
    if bill_type not in {"IP", "OP"}:
        raise HTTPException(status_code=422, detail="bill_type must be IP or OP.")

    connection = None
    cursor = None

    headers = [
        "Bill Number",
        "Bill Type",
        "Bill Date",
        "Created On",
        "Billed By",
        "Patient Name",
        "Patient ID / UHID",
        "Mobile",
        "Doctor",
        "Psychologist",
        "Admission Date",
        "Discharge Date",
        "Room Type",
        "Bed Number",
        "Total Amount",
        "Payments Received",
        "Refund Amount",
        "Net Paid",
        "Deposit Balance",
        "Outstanding",
        "Payment Status",
        "Refund Status",
    ]

    def csv_line(values):
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\r\n")
        writer.writerow(values)
        return buffer.getvalue()

    try:
        connection = get_db_connection()

        # Run compatibility setup before opening the named streaming cursor.
        with connection.cursor() as setup_cursor:
            ensure_payment_table(setup_cursor)
        connection.commit()

        where_clause, parameters = build_bill_filters(
            search=search,
            bill_type=bill_type,
            payment_status=status_filter,
            date_filter=date_filter,
            date_from=date_from,
            date_to=date_to,
            billed_by=billed_by,
        )

        query = f"""
            SELECT
                b.bill_number,
                b.bill_type,
                b.bill_date,
                b.created_at,
                bill_creator.full_name AS created_by_name,
                p.name AS patient_name,
                p.patient_id,
                p.mobile,
                b.doctor_name,
                b.psychologist_name,
                b.admission_date,
                b.discharge_date,
                b.room_type_name,
                b.bed_number,
                COALESCE(b.total_amount, 0) AS total_amount,
                COALESCE(payments.amount_paid, 0) AS total_payments,
                COALESCE(refunds.total_refunds, 0) AS total_refunds,
                {NET_PAID_SQL} AS net_paid,
                COALESCE(ip_deposit_ledger.balance, 0) AS ledger_deposit_balance,
                CASE WHEN b.bill_type = 'IP'
                    THEN {DEPOSIT_BALANCE_SQL}
                    ELSE 0
                END AS deposit_balance,
                {OUTSTANDING_SQL} AS outstanding_amount,
                CASE
                    WHEN COALESCE(b.total_amount, 0) <= 0 THEN 'Paid'
                    WHEN {GROSS_PAID_SQL} >= COALESCE(b.total_amount, 0) THEN 'Paid'
                    WHEN {GROSS_PAID_SQL} > 0 THEN 'Partially Paid'
                    ELSE 'Unpaid'
                END AS payment_status,
                CASE
                    WHEN COALESCE(refunds.total_refunds, 0) <= 0 THEN 'Not Refunded'
                    WHEN COALESCE(refunds.total_refunds, 0) >= COALESCE(payments.amount_paid, 0) THEN 'Fully Refunded'
                    ELSE 'Partially Refunded'
                END AS refund_status
            {BILL_FROM_SQL}
            {where_clause}
            ORDER BY b.created_at DESC, b.id DESC
        """

        cursor = connection.cursor(
            name=f"billing_export_{id(connection)}",
            cursor_factory=RealDictCursor,
        )
        cursor.itersize = 1000
        cursor.execute(query, tuple(parameters))

        yield "\ufeff" + csv_line(headers)

        while True:
            batch = cursor.fetchmany(1000)
            if not batch:
                break

            for row in batch:
                yield csv_line([
                    row.get("bill_number"),
                    row.get("bill_type"),
                    row.get("bill_date"),
                    row.get("created_at"),
                    row.get("created_by_name"),
                    row.get("patient_name"),
                    row.get("patient_id"),
                    row.get("mobile"),
                    row.get("doctor_name"),
                    row.get("psychologist_name"),
                    row.get("admission_date"),
                    row.get("discharge_date"),
                    row.get("room_type_name"),
                    row.get("bed_number"),
                    row.get("total_amount"),
                    row.get("total_payments"),
                    row.get("total_refunds"),
                    row.get("net_paid"),
                    row.get("deposit_balance"),
                    row.get("outstanding_amount"),
                    row.get("payment_status"),
                    row.get("refund_status"),
                ])

    except HTTPException:
        raise
    except Exception:
        logger.exception("Unable to stream billing CSV export.")
        raise
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass
