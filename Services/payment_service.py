from decimal import Decimal

import psycopg2
from fastapi import HTTPException
from psycopg2.extras import RealDictCursor

from Core.logger import get_logger
from Schemas.billing_schema import RecordPaymentRequest
from Services.advance_service import record_advance_bill_payment
from Utils.billing_helpers import (
    ensure_payment_table,
    get_db_connection,
    serialize_row,
)

logger = get_logger(__name__)


def record_payment_service(
    bill_id: int,
    payload: RecordPaymentRequest,
    created_by: int,
):
    # General Advance applications are processed by the patient-advance
    # ledger. IP Deposit is no longer a selectable payment method; it is
    # consumed automatically when an IP bill develops an outstanding balance.
    # Existing cash/UPI/card payment flow below remains unchanged.
    if payload.payment_method == "IP Deposit":
        raise HTTPException(
            status_code=422,
            detail="IP Deposit is applied automatically against IP bill outstanding amounts. Do not select it as a payment method.",
        )

    if payload.payment_method == "Advance":
        lookup_connection = get_db_connection()
        try:
            with lookup_connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    "SELECT patient_db_id FROM public.bills WHERE id = %s",
                    (bill_id,),
                )
                bill_row = cursor.fetchone()
                if not bill_row:
                    raise HTTPException(status_code=404, detail="Bill not found.")
                return record_advance_bill_payment(
                    bill_id=bill_id,
                    patient_id=bill_row["patient_db_id"],
                    amount=payload.amount,
                    created_by=created_by,
                    notes=payload.notes,
                    payment_method=payload.payment_method,
                    reference_number=payload.reference_number,
                )
        finally:
            lookup_connection.close()

    connection = None

    try:
        connection = get_db_connection()

        with connection:
            with connection.cursor(
                cursor_factory=RealDictCursor
            ) as cursor:
                ensure_payment_table(cursor)

                # Lock the bill to prevent concurrent overpayments.
                cursor.execute(
                    """
                    SELECT id, total_amount, bill_type
                    FROM public.bills
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (bill_id,),
                )
                bill = cursor.fetchone()

                if bill is None:
                    raise HTTPException(
                        status_code=404,
                        detail="Bill not found.",
                    )

                cursor.execute(
                    """
                    SELECT
                        COALESCE(payments.amount_paid, 0)
                            + COALESCE((
                                SELECT SUM(t.amount)
                                FROM public.patient_advance_transactions t
                                WHERE t.bill_id = requested_bill.bill_id
                                  AND t.transaction_type = 'IP_DEPOSIT_USED'
                            ), 0)
                            - COALESCE((
                                SELECT SUM(r.amount)
                                FROM public.patient_advance_transactions r
                                JOIN public.patient_advance_transactions original
                                  ON original.id = r.related_transaction_id
                                WHERE original.bill_id = requested_bill.bill_id
                                  AND original.transaction_type = 'IP_DEPOSIT_USED'
                                  AND r.transaction_type = 'REVERSAL'
                                  AND r.source_account = 'BILL'
                                  AND r.destination_account = 'IP_DEPOSIT'
                            ), 0) AS gross_paid,
                        COALESCE(refunds.total_refunded, 0)
                            AS total_refunded
                    FROM (SELECT %s::BIGINT AS bill_id) requested_bill
                    LEFT JOIN (
                        SELECT bill_id, SUM(COALESCE(bill_applied_amount, amount)) AS amount_paid
                        FROM public.bill_payments
                        WHERE bill_id = %s
                        GROUP BY bill_id
                    ) payments
                        ON payments.bill_id = requested_bill.bill_id
                    LEFT JOIN (
                        SELECT bill_id, SUM(refund_amount) AS total_refunded
                        FROM public.payment_refunds
                        WHERE bill_id = %s
                        GROUP BY bill_id
                    ) refunds
                        ON refunds.bill_id = requested_bill.bill_id
                    """,
                    (bill_id, bill_id, bill_id),
                )

                financials = cursor.fetchone()

                gross_paid = Decimal(
                    str(financials["gross_paid"] or 0)
                )
                total_refunded = Decimal(
                    str(financials["total_refunded"] or 0)
                )

                # Refunds do not reopen a bill that was already paid.
                net_paid = max(gross_paid - total_refunded, Decimal("0.00"))
                total = Decimal(str(bill["total_amount"]))
                outstanding = max(Decimal("0.00"), total - gross_paid)

                if payload.amount <= 0:
                    raise HTTPException(
                        status_code=422,
                        detail="Payment amount must be greater than zero.",
                    )

                if str(bill.get("bill_type", "")).upper() == "OP":
                    if gross_paid + payload.amount > total:
                        raise HTTPException(
                            status_code=422,
                            detail="Payment amount cannot exceed the remaining OP bill balance.",
                        )

                # IP bills intentionally allow overpayment; retained excess is the IP deposit.

                # Save the authenticated user's ID as the payment creator.
                # PostgreSQL generates receipt_number automatically.
                cursor.execute(
                    """
                    INSERT INTO public.bill_payments (
                        bill_id,
                        amount,
                        payment_date,
                        payment_method,
                        reference_number,
                        notes,
                        created_by
                    )
                    VALUES (%s, %s, CURRENT_TIMESTAMP, %s, %s, %s, %s)
                    RETURNING *
                    """,
                    (
                        bill_id,
                        payload.amount,
                        payload.payment_method,
                        payload.reference_number,
                        payload.notes,
                        created_by,
                    ),
                )

                payment_row = dict(cursor.fetchone())
                payment_timestamp = payment_row["payment_date"]
                payment = serialize_row(payment_row)

                new_gross_paid = gross_paid + payload.amount

                # OP bill_date is the timestamp of the payment that first
                # takes the bill from not-fully-paid to fully paid. The bill
                # row is already locked above, so concurrent payments cannot
                # assign competing finalization timestamps.
                if (
                    str(bill.get("bill_type", "")).upper() == "OP"
                    and gross_paid < total
                    and new_gross_paid >= total
                ):
                    cursor.execute(
                        """
                        UPDATE public.bills
                        SET bill_date = %s
                        WHERE id = %s
                          AND bill_date IS NULL
                        """,
                        (payment_timestamp, bill_id),
                    )
                new_net_paid = max(new_gross_paid - total_refunded, Decimal("0.00"))
                new_outstanding = max(Decimal("0.00"), total - new_gross_paid)

                if total <= 0 or new_gross_paid >= total:
                    payment_status = "Paid"
                elif new_gross_paid > 0:
                    payment_status = "Partially Paid"
                else:
                    payment_status = "Unpaid"

                payment["gross_paid_after_payment"] = float(
                    new_gross_paid
                )
                payment["total_refunded"] = float(total_refunded)
                payment["amount_paid_after_payment"] = float(
                    new_net_paid
                )
                payment["net_paid_after_payment"] = float(
                    new_net_paid
                )
                payment["outstanding_amount"] = float(
                    new_outstanding
                )
                payment["payment_status"] = payment_status

                return payment

    except HTTPException:
        raise

    except psycopg2.Error:
        logger.exception(
            "Database error recording payment for bill %s.",
            bill_id,
        )
        raise HTTPException(
            status_code=500,
            detail="Unable to record the payment.",
        )

    except Exception:
        logger.exception(
            "Unexpected error recording payment for bill %s.",
            bill_id,
        )
        raise HTTPException(
            status_code=500,
            detail=(
                "An unexpected error occurred while recording the payment."
            ),
        )

    finally:
        if connection is not None:
            connection.close()
