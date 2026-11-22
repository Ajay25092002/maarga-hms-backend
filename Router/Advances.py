from datetime import date
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from Router.Login import get_current_user
from Schemas.advance_schema import (
    AdvancePaymentRequest,
    AdvanceRefundRequest,
    RecordAdvanceRequest,
)
from Services import advance_service
from Services.advance_pdf_service import generate_advance_receipt_pdf

router = APIRouter(prefix="/api/advances", tags=["Patient Advances"])


def _user_and_permission(current, permission):
    user = current.get("user", {})
    permissions = user.get("permissions") or {}
    if permissions.get(permission) is not True:
        raise HTTPException(status_code=403, detail="You do not have permission to perform this advance operation.")
    return user


@router.get("/dashboard")
def advance_dashboard(current=Depends(get_current_user)):
    _user_and_permission(current, "advances.view")
    return advance_service.get_dashboard_summary()


@router.get("/reports")
def advance_reports(
    report_type: str = Query(default="collections", pattern="^(collections|utilization|balances|refunds)$"),
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    search: Optional[str] = Query(default=None, max_length=100),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    current=Depends(get_current_user),
):
    _user_and_permission(current, "advances.reports.view")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="date_from cannot be later than date_to.")
    return advance_service.get_advance_report(
        report_type,
        date_from.isoformat() if date_from else None,
        date_to.isoformat() if date_to else None,
        search,
        page=page,
        page_size=page_size,
    )


@router.get("/patient/{patient_id}/balance")
def patient_advance_balance(
    patient_id: int,
    current=Depends(get_current_user),
):
    user = current.get("user", {})
    permissions = user.get("permissions") or {}
    if not any(permissions.get(key) is True for key in ("advances.view", "advances.apply", "advances.refunds.view", "advances.refunds.create")):
        raise HTTPException(status_code=403, detail="You do not have permission to view patient advance balances.")
    return advance_service.get_patient_balance(patient_id)


@router.get("/patient/{patient_id}/ip-admissions")
def patient_ip_admissions(
    patient_id: int,
    current=Depends(get_current_user),
):
    _user_and_permission(current, "advances.view")
    return advance_service.list_patient_ip_bills(patient_id)


@router.get("/patient/{patient_id}/history")
def patient_advance_history(
    patient_id: int,
    current=Depends(get_current_user),
):
    _user_and_permission(current, "advances.view")
    return advance_service.get_patient_history(patient_id)


@router.post("", status_code=status.HTTP_201_CREATED)
def create_advance(
    payload: RecordAdvanceRequest,
    current=Depends(get_current_user),
):
    user = _user_and_permission(current, "advances.create")
    return advance_service.create_advance(
        payload.model_dump(),
        user["id"],
    )


@router.post("/apply-to-bill", status_code=status.HTTP_201_CREATED)
def apply_advance_to_bill(
    payload: AdvancePaymentRequest,
    current=Depends(get_current_user),
):
    user = _user_and_permission(current, "advances.apply")
    return advance_service.record_advance_bill_payment(
        bill_id=payload.bill_id,
        patient_id=payload.patient_id,
        amount=payload.amount,
        created_by=user["id"],
        notes=payload.notes,
        payment_method="Advance",
    )


@router.post("/apply-ip-deposit", status_code=status.HTTP_409_CONFLICT)
def apply_ip_deposit_to_bill(
    payload: AdvancePaymentRequest,
    current=Depends(get_current_user),
):
    _user_and_permission(current, "advances.apply")
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="IP Deposit is applied automatically when an IP bill has an outstanding balance. Manual IP Deposit payments are disabled.",
    )

@router.get("")
def list_advances(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    search: Optional[str] = Query(default=None, max_length=100),
    payment_method: Optional[str] = Query(default=None, max_length=50),
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    status_filter: Optional[str] = Query(default=None, alias="status"),
    current=Depends(get_current_user),
):
    _user_and_permission(current, "advances.view")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="date_from cannot be later than date_to.")
    return advance_service.list_advances(
        page=page,
        page_size=page_size,
        search=search,
        payment_method=payment_method,
        date_from=date_from.isoformat() if date_from else None,
        date_to=date_to.isoformat() if date_to else None,
        status_filter=status_filter,
    )



@router.get("/refunds")
def list_advance_refunds(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    search: Optional[str] = Query(default=None, max_length=100),
    refund_method: Optional[str] = Query(default=None, max_length=50),
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    current=Depends(get_current_user),
):
    _user_and_permission(current, "advances.refunds.view")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="date_from cannot be later than date_to.")
    return advance_service.list_advance_refunds(
        page, page_size, search, refund_method,
        date_from.isoformat() if date_from else None,
        date_to.isoformat() if date_to else None,
    )


@router.get("/refunds/{transaction_id}")
def advance_refund_details(transaction_id: int, current=Depends(get_current_user)):
    _user_and_permission(current, "advances.refunds.view")
    return advance_service.get_advance_refund(transaction_id)

@router.get("/{advance_id}/receipt-pdf")
def advance_receipt_pdf(
    advance_id: int,
    current=Depends(get_current_user),
):
    _user_and_permission(current, "advances.view")
    return generate_advance_receipt_pdf(advance_id)


@router.post("/{advance_id}/refund", status_code=status.HTTP_201_CREATED)
def refund_patient_advance(
    advance_id: int,
    payload: AdvanceRefundRequest,
    current=Depends(get_current_user),
):
    user = _user_and_permission(current, "advances.refunds.create")
    return advance_service.refund_advance(
        advance_id,
        payload.model_dump(),
        user["id"],
    )


@router.get("/{advance_id}")
def advance_details(
    advance_id: int,
    current=Depends(get_current_user),
):
    _user_and_permission(current, "advances.view")
    return advance_service.get_advance(advance_id)
