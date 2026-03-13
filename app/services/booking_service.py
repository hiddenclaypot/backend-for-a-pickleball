"""
Service layer for booking business logic: conflict detection, creation, cancellation.
Uses SELECT FOR UPDATE row locking to prevent concurrent double-bookings.
"""
import uuid
import logging
from datetime import datetime

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.models.booking import Booking, BookingStatus
from app.models.court import Court
from app.utils.locking import with_lock_retry

logger = logging.getLogger(__name__)


class BookingConflictError(Exception):
    """Raised when a booking conflicts with an existing reservation."""


class BookingNotFoundError(Exception):
    """Raised when a requested booking does not exist."""


class BookingPermissionError(Exception):
    """Raised when a user lacks permission for a booking operation."""


def _find_conflicting_booking(
    db: Session,
    court_id: uuid.UUID,
    start_time: datetime,
    end_time: datetime,
    exclude_id: uuid.UUID | None = None,
) -> Booking | None:
    """
    Query for an existing active booking that overlaps the given time window.
    Applies SELECT FOR UPDATE to lock candidate rows and prevent race conditions.
    """
    query = (
        db.query(Booking)
        .filter(
            Booking.court_id == court_id,
            Booking.status.in_([BookingStatus.pending, BookingStatus.confirmed]),
            or_(
                and_(Booking.start_time < end_time, Booking.end_time > start_time),
            ),
        )
    )
    if exclude_id:
        query = query.filter(Booking.id != exclude_id)
    return query.with_for_update().first()


def _do_create_booking(
    db: Session,
    user_id: uuid.UUID,
    court_id: uuid.UUID,
    start_time: datetime,
    end_time: datetime,
    notes: str | None,
    total_amount: float,
) -> Booking:
    """
    Inner creation logic executed inside a lock-retry wrapper.
    Checks for conflicts with row-level locking before inserting.
    """
    conflict = _find_conflicting_booking(db, court_id, start_time, end_time)
    if conflict:
        raise BookingConflictError(
            f"Court is already booked from {conflict.start_time} to {conflict.end_time}"
        )

    booking = Booking(
        user_id=user_id,
        court_id=court_id,
        start_time=start_time,
        end_time=end_time,
        notes=notes,
        total_amount=total_amount,
        status=BookingStatus.pending,
    )
    db.add(booking)
    db.commit()
    db.refresh(booking)
    logger.info("Created booking %s for user %s on court %s", booking.id, user_id, court_id)
    return booking


def create_booking(
    db: Session,
    user_id: uuid.UUID,
    court_id: uuid.UUID,
    start_time: datetime,
    end_time: datetime,
    notes: str | None = None,
) -> Booking:
    """
    Create a new booking with conflict detection and row-level locking.
    Raises BookingConflictError if the slot is taken.
    """
    court = db.query(Court).filter(Court.id == court_id, Court.is_active == True).first()
    if not court:
        raise BookingNotFoundError(f"Court {court_id} not found or inactive")

    duration_hours = (end_time - start_time).total_seconds() / 3600
    total_amount = float(court.hourly_rate) * duration_hours

    return with_lock_retry(
        _do_create_booking,
        db,
        user_id,
        court_id,
        start_time,
        end_time,
        notes,
        total_amount,
    )


def confirm_booking(db: Session, booking_id: uuid.UUID) -> Booking:
    """Transition a pending booking to confirmed status."""
    booking = db.query(Booking).filter(Booking.id == booking_id).first()
    if not booking:
        raise BookingNotFoundError(f"Booking {booking_id} not found")
    if booking.status != BookingStatus.pending:
        raise ValueError(f"Cannot confirm booking with status {booking.status}")
    booking.status = BookingStatus.confirmed
    booking.version += 1
    db.commit()
    db.refresh(booking)
    return booking


def cancel_booking(
    db: Session,
    booking_id: uuid.UUID,
    user_id: uuid.UUID | None = None,
    is_superuser: bool = False,
) -> Booking:
    """
    Cancel a booking. Validates ownership unless the caller is a superuser.
    """
    booking = db.query(Booking).filter(Booking.id == booking_id).first()
    if not booking:
        raise BookingNotFoundError(f"Booking {booking_id} not found")

    if user_id and booking.user_id != user_id and not is_superuser:
        raise BookingPermissionError("Not authorized to cancel this booking")

    if booking.status in [BookingStatus.completed, BookingStatus.cancelled]:
        raise ValueError(f"Cannot cancel a {booking.status.value} booking")

    booking.status = BookingStatus.cancelled
    booking.version += 1
    db.commit()
    db.refresh(booking)
    logger.info("Cancelled booking %s", booking_id)
    return booking


def get_user_bookings(db: Session, user_id: uuid.UUID) -> list[Booking]:
    return db.query(Booking).filter(Booking.user_id == user_id).all()


def get_booking(
    db: Session,
    booking_id: uuid.UUID,
    user_id: uuid.UUID | None = None,
    is_superuser: bool = False,
) -> Booking:
    booking = db.query(Booking).filter(Booking.id == booking_id).first()
    if not booking:
        raise BookingNotFoundError(f"Booking {booking_id} not found")
    if user_id and booking.user_id != user_id and not is_superuser:
        raise BookingPermissionError("Not authorized to view this booking")
    return booking
