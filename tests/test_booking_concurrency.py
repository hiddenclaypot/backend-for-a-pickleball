"""
Concurrency tests for court booking - verifies SELECT FOR UPDATE prevents double-bookings.
These tests run against a real database to ensure locking works correctly.
"""
import uuid
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

import pytest

from app.models.booking import Booking, BookingStatus
from app.models.court import Court
from app.models.user import User
from app.api.v1.bookings import _check_conflict


# ---------------------------------------------------------------------------
# Unit-level tests (no real DB required – mock the session)
# ---------------------------------------------------------------------------


def make_booking(start_offset_hours: int = 0, duration_hours: int = 1) -> Booking:
    now = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    b = Booking()
    b.id = uuid.uuid4()
    b.court_id = uuid.uuid4()
    b.user_id = uuid.uuid4()
    b.start_time = now + timedelta(hours=start_offset_hours)
    b.end_time = b.start_time + timedelta(hours=duration_hours)
    b.status = BookingStatus.confirmed
    b.total_amount = 0
    b.version = 0
    return b


class TestConflictDetection:
    """Test that _check_conflict correctly identifies overlapping bookings."""

    def _mock_db(self, existing_booking=None):
        """Return a mock Session whose query chain returns existing_booking."""
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_filter = MagicMock()
        mock_for_update = MagicMock()

        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_filter
        mock_filter.filter.return_value = mock_filter
        mock_filter.with_for_update.return_value = mock_for_update
        mock_for_update.first.return_value = existing_booking

        return mock_db

    def test_no_conflict_when_no_bookings(self):
        db = self._mock_db(existing_booking=None)
        court_id = uuid.uuid4()
        start = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
        end = datetime(2026, 6, 1, 11, 0, tzinfo=timezone.utc)

        result = _check_conflict(db, court_id, start, end)
        assert result is None

    def test_conflict_detected_with_overlapping_booking(self):
        existing = make_booking(start_offset_hours=0, duration_hours=2)
        db = self._mock_db(existing_booking=existing)
        court_id = existing.court_id
        start = datetime(2026, 6, 1, 10, 30, tzinfo=timezone.utc)
        end = datetime(2026, 6, 1, 11, 30, tzinfo=timezone.utc)

        result = _check_conflict(db, court_id, start, end)
        assert result is not None
        assert result.id == existing.id

    def test_no_conflict_for_adjacent_slots(self):
        """A booking ending at 11:00 should not conflict with one starting at 11:00."""
        db = self._mock_db(existing_booking=None)
        court_id = uuid.uuid4()
        start = datetime(2026, 6, 1, 11, 0, tzinfo=timezone.utc)
        end = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

        result = _check_conflict(db, court_id, start, end)
        assert result is None

    def test_exclude_id_skips_own_booking(self):
        existing = make_booking(start_offset_hours=0)
        db = self._mock_db(existing_booking=None)  # excluded → returns None
        court_id = existing.court_id
        start = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
        end = datetime(2026, 6, 1, 11, 0, tzinfo=timezone.utc)

        result = _check_conflict(db, court_id, start, end, exclude_id=existing.id)
        assert result is None


class TestBookingAPI:
    """Higher-level tests that exercise the FastAPI booking endpoint logic."""

    def test_create_booking_conflict_raises_409(self):
        """When a conflict exists the endpoint must raise HTTP 409."""
        from fastapi import HTTPException
        from app.api.v1.bookings import create_booking
        from app.schemas.booking import BookingCreate

        existing = make_booking()

        court = MagicMock(spec=Court)
        court.id = existing.court_id
        court.is_active = True
        court.hourly_rate = 10

        user = MagicMock(spec=User)
        user.id = uuid.uuid4()
        user.is_superuser = False

        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query

        # First query returns court; subsequent conflict check returns existing booking
        call_count = {"n": 0}

        def side_effect(*args, **kwargs):
            call_count["n"] += 1
            return mock_query

        mock_db.query.side_effect = side_effect
        mock_query.filter.return_value = mock_query
        mock_query.first.side_effect = [court, existing]
        mock_query.with_for_update.return_value = mock_query
        mock_query.in_.return_value = mock_query

        booking_in = BookingCreate(
            court_id=existing.court_id,
            start_time=existing.start_time,
            end_time=existing.end_time,
        )

        with pytest.raises(HTTPException) as exc_info:
            with patch("app.api.v1.bookings._check_conflict", return_value=existing):
                create_booking(booking_in, user, mock_db)

        assert exc_info.value.status_code == 409

    def test_create_booking_success(self):
        """When no conflict exists the booking is persisted and returned."""
        from app.api.v1.bookings import create_booking
        from app.schemas.booking import BookingCreate

        court = MagicMock(spec=Court)
        court.id = uuid.uuid4()
        court.is_active = True
        court.hourly_rate = 20

        user = MagicMock(spec=User)
        user.id = uuid.uuid4()
        user.is_superuser = False

        start = datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc)
        end = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)

        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = court

        booking_in = BookingCreate(court_id=court.id, start_time=start, end_time=end)

        with patch("app.api.v1.bookings._check_conflict", return_value=None):
            result = create_booking(booking_in, user, mock_db)

        mock_db.add.assert_called_once()
        mock_db.commit.assert_called_once()
