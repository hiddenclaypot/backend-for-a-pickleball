import uuid
from datetime import datetime, time
from decimal import Decimal
from pydantic import BaseModel, field_validator
from typing import Optional

from app.models.booking import BookingStatus
from app.models.payment import PaymentStatus, SubscriptionStatus


class CourtCreate(BaseModel):
    name: str
    facility: str
    description: Optional[str] = None
    hourly_rate: Decimal
    is_active: bool = True


class CourtUpdate(BaseModel):
    name: Optional[str] = None
    facility: Optional[str] = None
    description: Optional[str] = None
    hourly_rate: Optional[Decimal] = None
    is_active: Optional[bool] = None


class TimeSlotCreate(BaseModel):
    day_of_week: int  # 0=Monday ... 6=Sunday
    start_time: time
    end_time: time
    is_active: bool = True

    @field_validator("day_of_week")
    @classmethod
    def validate_day(cls, v: int) -> int:
        if v < 0 or v > 6:
            raise ValueError("day_of_week must be 0-6")
        return v


class TimeSlotResponse(BaseModel):
    id: uuid.UUID
    court_id: uuid.UUID
    day_of_week: int
    start_time: time
    end_time: time
    is_active: bool

    model_config = {"from_attributes": True}


class CourtResponse(BaseModel):
    id: uuid.UUID
    name: str
    facility: str
    description: Optional[str]
    is_active: bool
    hourly_rate: Decimal
    time_slots: list[TimeSlotResponse] = []
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class BookingCreate(BaseModel):
    court_id: uuid.UUID
    start_time: datetime
    end_time: datetime
    notes: Optional[str] = None

    @field_validator("end_time")
    @classmethod
    def end_after_start(cls, v: datetime, info) -> datetime:
        if "start_time" in info.data and v <= info.data["start_time"]:
            raise ValueError("end_time must be after start_time")
        return v


class BookingUpdate(BaseModel):
    notes: Optional[str] = None
    status: Optional[BookingStatus] = None


class BookingResponse(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    court_id: uuid.UUID
    start_time: datetime
    end_time: datetime
    status: BookingStatus
    total_amount: Decimal
    nylas_event_id: Optional[str]
    stripe_payment_intent_id: Optional[str]
    notes: Optional[str]
    version: int
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class PaymentResponse(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    booking_id: Optional[uuid.UUID]
    amount: Decimal
    currency: str
    status: PaymentStatus
    stripe_payment_intent_id: Optional[str]
    stripe_invoice_id: Optional[str]
    retry_count: int
    next_retry_at: Optional[datetime]
    failure_reason: Optional[str]
    created_at: datetime

    model_config = {"from_attributes": True}


class SubscriptionCreate(BaseModel):
    price_id: str  # Stripe Price ID


class SubscriptionResponse(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    stripe_subscription_id: str
    stripe_price_id: str
    status: SubscriptionStatus
    current_period_start: Optional[datetime]
    current_period_end: Optional[datetime]
    cancelled_at: Optional[datetime]
    created_at: datetime

    model_config = {"from_attributes": True}
