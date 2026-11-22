from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


PaymentMethod = Literal["Cash", "UPI", "Card", "Bank Transfer", "Cheque"]


class RecordAdvanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    patient_id: int = Field(gt=0)
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    payment_method: PaymentMethod
    reference_number: Optional[str] = Field(default=None, max_length=150)
    notes: Optional[str] = Field(default=None, max_length=2000)

    @field_validator("reference_number", "notes")
    @classmethod
    def normalize_text(cls, value):
        if value is None:
            return None
        value = value.strip()
        return value or None


class AdvancePaymentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    patient_id: int = Field(gt=0)
    bill_id: int = Field(gt=0)
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    notes: Optional[str] = Field(default=None, max_length=2000)


class IPDepositTransferRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    patient_id: int = Field(gt=0)
    ip_bill_id: int = Field(gt=0)
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    notes: Optional[str] = Field(default=None, max_length=2000)


class AdvanceRefundRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    refund_method: PaymentMethod
    reference_number: Optional[str] = Field(default=None, max_length=150)
    reason: str = Field(min_length=3, max_length=500)
    notes: Optional[str] = Field(default=None, max_length=2000)

    @field_validator("reason", "reference_number", "notes")
    @classmethod
    def normalize_text(cls, value):
        if value is None:
            return None
        value = value.strip()
        return value or None
