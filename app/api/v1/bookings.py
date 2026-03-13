import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.api.deps import get_db, CurrentUser
from app.models.booking import Booking, BookingStatus
from app.models.court import Court
from app.schemas.booking import BookingCreate, BookingResponse, BookingUpdate

router = APIRouter()


def _check_conflict(db: Session, court_id: uuid.UUID, start_time, end_time, exclude_id=None):
    """Return True if a conflicting confirmed/pending booking exists (uses SELECT FOR UPDATE)."""
    query = db.query(Booking).filter(
        Booking.court_id == court_id,
        Booking.status.in_([BookingStatus.pending, BookingStatus.confirmed]),
        or_(
            and_(Booking.start_time < end_time, Booking.end_time > start_time),
        ),
    )
    if exclude_id:
        query = query.filter(Booking.id != exclude_id)
    # Lock rows to prevent concurrent double-bookings
    return query.with_for_update().first()


@router.get("/", response_model=list[BookingResponse])
def list_my_bookings(current_user: CurrentUser, db: Annotated[Session, Depends(get_db)]):
    return db.query(Booking).filter(Booking.user_id == current_user.id).all()


@router.get("/{booking_id}", response_model=BookingResponse)
def get_booking(
    booking_id: uuid.UUID,
    current_user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
):
    booking = db.query(Booking).filter(Booking.id == booking_id).first()
    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    if booking.user_id != current_user.id and not current_user.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")
    return booking


@router.post("/", response_model=BookingResponse, status_code=status.HTTP_201_CREATED)
def create_booking(
    booking_in: BookingCreate,
    current_user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
):
    court = db.query(Court).filter(Court.id == booking_in.court_id, Court.is_active == True).first()
    if not court:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Court not found or inactive")

    conflict = _check_conflict(db, booking_in.court_id, booking_in.start_time, booking_in.end_time)
    if conflict:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Court is already booked for this time slot",
        )

    duration_hours = (booking_in.end_time - booking_in.start_time).total_seconds() / 3600
    total_amount = float(court.hourly_rate) * duration_hours

    booking = Booking(
        user_id=current_user.id,
        court_id=booking_in.court_id,
        start_time=booking_in.start_time,
        end_time=booking_in.end_time,
        notes=booking_in.notes,
        total_amount=total_amount,
        status=BookingStatus.pending,
    )
    db.add(booking)
    db.commit()
    db.refresh(booking)
    return booking


@router.patch("/{booking_id}", response_model=BookingResponse)
def update_booking(
    booking_id: uuid.UUID,
    update_data: BookingUpdate,
    current_user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
):
    booking = db.query(Booking).filter(Booking.id == booking_id).first()
    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    if booking.user_id != current_user.id and not current_user.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

    for field, value in update_data.model_dump(exclude_none=True).items():
        setattr(booking, field, value)
    booking.version += 1
    db.commit()
    db.refresh(booking)
    return booking


@router.delete("/{booking_id}", status_code=status.HTTP_204_NO_CONTENT)
def cancel_booking(
    booking_id: uuid.UUID,
    current_user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
):
    booking = db.query(Booking).filter(Booking.id == booking_id).first()
    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    if booking.user_id != current_user.id and not current_user.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")
    if booking.status in [BookingStatus.completed, BookingStatus.cancelled]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot cancel a {booking.status.value} booking",
        )
    booking.status = BookingStatus.cancelled
    booking.version += 1
    db.commit()
