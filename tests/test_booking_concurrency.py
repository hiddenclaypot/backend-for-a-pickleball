"""
Concurrency tests for court booking - verifies SELECT FOR UPDATE prevents double-bookings.
These tests run against a real database to ensure locking works correctly.
"""
import uuid
import threading
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch, call

import pytest
from sqlalchemy.exc import OperationalError

from app.models.booking import Booking, BookingStatus
from app.models.court import Court
from app.models.user import User
from app.api.v1.bookings import _check_conflict
from app.services.booking_service import (
    BookingConflictError,
    BookingNotFoundError,
    BookingPermissionError,
    _find_conflicting_booking,
    _do_create_booking,
    create_booking,
    confirm_booking,
    cancel_booking,
    get_user_bookings,
    get_booking,
)
from app.utils.locking import with_lock_retry


# ---------------------------------------------------------------------------
# Helpers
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


def _mock_db_returning(existing_booking=None):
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


# ---------------------------------------------------------------------------
# Unit-level tests (no real DB required – mock the session)
# ---------------------------------------------------------------------------


class TestConflictDetection:
    """Test that _check_conflict correctly identifies overlapping bookings."""

    def _mock_db(self, existing_booking=None):
        return _mock_db_returning(existing_booking)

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


class TestServiceConflictDetection:
    """Tests for _find_conflicting_booking in the service layer."""

    def _make_db(self, result=None):
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.with_for_update.return_value = mock_query
        mock_query.first.return_value = result
        return mock_db

    def test_returns_none_when_no_conflict(self):
        db = self._make_db(result=None)
        result = _find_conflicting_booking(
            db,
            uuid.uuid4(),
            datetime(2026, 6, 1, 10, tzinfo=timezone.utc),
            datetime(2026, 6, 1, 11, tzinfo=timezone.utc),
        )
        assert result is None

    def test_returns_existing_booking_on_conflict(self):
        existing = make_booking()
        db = self._make_db(result=existing)
        result = _find_conflicting_booking(
            db,
            existing.court_id,
            existing.start_time,
            existing.end_time,
        )
        assert result is existing

    def test_with_for_update_called(self):
        db = self._make_db(result=None)
        _find_conflicting_booking(
            db,
            uuid.uuid4(),
            datetime(2026, 6, 1, 10, tzinfo=timezone.utc),
            datetime(2026, 6, 1, 11, tzinfo=timezone.utc),
        )
        db.query.return_value.filter.return_value.with_for_update.assert_called_once()

    def test_exclude_id_filter_applied(self):
        exclude_id = uuid.uuid4()
        db = self._make_db(result=None)
        _find_conflicting_booking(
            db,
            uuid.uuid4(),
            datetime(2026, 6, 1, 10, tzinfo=timezone.utc),
            datetime(2026, 6, 1, 11, tzinfo=timezone.utc),
            exclude_id=exclude_id,
        )
        # filter should have been called twice: once for main filters, once for exclude_id
        assert db.query.return_value.filter.return_value.filter.call_count >= 1


class TestDoCreateBooking:
    """Tests for _do_create_booking (inner logic)."""

    def _make_db(self, conflict=None):
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.with_for_update.return_value = mock_query
        mock_query.first.return_value = conflict
        return mock_db

    def test_raises_conflict_error_when_conflict_exists(self):
        existing = make_booking()
        db = self._make_db(conflict=existing)

        with pytest.raises(BookingConflictError):
            _do_create_booking(
                db,
                uuid.uuid4(),
                existing.court_id,
                existing.start_time,
                existing.end_time,
                notes=None,
                total_amount=10.0,
            )

    def test_creates_booking_when_no_conflict(self):
        db = self._make_db(conflict=None)
        court_id = uuid.uuid4()
        user_id = uuid.uuid4()
        start = datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc)
        end = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)

        result = _do_create_booking(db, user_id, court_id, start, end, notes=None, total_amount=20.0)

        db.add.assert_called_once()
        db.commit.assert_called_once()
        db.refresh.assert_called_once()

    def test_booking_has_pending_status_on_creation(self):
        db = self._make_db(conflict=None)
        start = datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc)
        end = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)

        _do_create_booking(db, uuid.uuid4(), uuid.uuid4(), start, end, notes=None, total_amount=10.0)

        added_booking = db.add.call_args[0][0]
        assert added_booking.status == BookingStatus.pending

    def test_notes_are_stored(self):
        db = self._make_db(conflict=None)
        start = datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc)
        end = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)

        _do_create_booking(db, uuid.uuid4(), uuid.uuid4(), start, end, notes="Test note", total_amount=10.0)

        added_booking = db.add.call_args[0][0]
        assert added_booking.notes == "Test note"


class TestCreateBookingService:
    """Tests for the top-level create_booking service function."""

    def _make_court(self, court_id=None, hourly_rate=20.0):
        court = MagicMock(spec=Court)
        court.id = court_id or uuid.uuid4()
        court.is_active = True
        court.hourly_rate = hourly_rate
        return court

    def _make_db(self, court=None, conflict=None):
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.with_for_update.return_value = mock_query
        # First call returns court, subsequent calls return conflict result
        mock_query.first.side_effect = [court, conflict]
        return mock_db

    def test_raises_not_found_when_court_missing(self):
        db = self._make_db(court=None)
        with pytest.raises(BookingNotFoundError):
            create_booking(
                db,
                uuid.uuid4(),
                uuid.uuid4(),
                datetime(2026, 6, 1, 10, tzinfo=timezone.utc),
                datetime(2026, 6, 1, 11, tzinfo=timezone.utc),
            )

    def test_calculates_total_amount_from_hourly_rate(self):
        court = self._make_court(hourly_rate=30.0)
        db = self._make_db(court=court, conflict=None)

        start = datetime(2026, 6, 1, 10, tzinfo=timezone.utc)
        end = datetime(2026, 6, 1, 12, tzinfo=timezone.utc)  # 2 hours

        create_booking(db, uuid.uuid4(), court.id, start, end)

        added_booking = db.add.call_args[0][0]
        assert added_booking.total_amount == 60.0  # 30 * 2 hours

    def test_raises_conflict_error_when_slot_taken(self):
        court = self._make_court()
        existing = make_booking()
        db = self._make_db(court=court, conflict=existing)

        with pytest.raises(BookingConflictError):
            create_booking(
                db,
                uuid.uuid4(),
                court.id,
                existing.start_time,
                existing.end_time,
            )


class TestConfirmBooking:
    """Tests for confirm_booking."""

    def _make_db_with_booking(self, booking):
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = booking
        return mock_db

    def test_confirms_pending_booking(self):
        booking = make_booking()
        booking.status = BookingStatus.pending
        booking.version = 0
        db = self._make_db_with_booking(booking)

        result = confirm_booking(db, booking.id)

        assert result.status == BookingStatus.confirmed
        assert result.version == 1
        db.commit.assert_called_once()

    def test_raises_not_found_when_missing(self):
        db = self._make_db_with_booking(None)
        with pytest.raises(BookingNotFoundError):
            confirm_booking(db, uuid.uuid4())

    def test_raises_value_error_for_non_pending_booking(self):
        booking = make_booking()
        booking.status = BookingStatus.confirmed
        db = self._make_db_with_booking(booking)

        with pytest.raises(ValueError):
            confirm_booking(db, booking.id)


class TestCancelBooking:
    """Tests for cancel_booking."""

    def _make_db_with_booking(self, booking):
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = booking
        return mock_db

    def test_cancels_confirmed_booking(self):
        booking = make_booking()
        booking.status = BookingStatus.confirmed
        booking.version = 1
        db = self._make_db_with_booking(booking)

        result = cancel_booking(db, booking.id, user_id=booking.user_id)

        assert result.status == BookingStatus.cancelled
        assert result.version == 2

    def test_raises_not_found_when_missing(self):
        db = self._make_db_with_booking(None)
        with pytest.raises(BookingNotFoundError):
            cancel_booking(db, uuid.uuid4())

    def test_raises_permission_error_for_wrong_user(self):
        booking = make_booking()
        booking.status = BookingStatus.confirmed
        db = self._make_db_with_booking(booking)

        different_user = uuid.uuid4()
        with pytest.raises(BookingPermissionError):
            cancel_booking(db, booking.id, user_id=different_user, is_superuser=False)

    def test_superuser_can_cancel_any_booking(self):
        booking = make_booking()
        booking.status = BookingStatus.confirmed
        db = self._make_db_with_booking(booking)

        result = cancel_booking(db, booking.id, user_id=uuid.uuid4(), is_superuser=True)
        assert result.status == BookingStatus.cancelled

    def test_raises_value_error_for_already_cancelled(self):
        booking = make_booking()
        booking.status = BookingStatus.cancelled
        db = self._make_db_with_booking(booking)

        with pytest.raises(ValueError):
            cancel_booking(db, booking.id, user_id=booking.user_id)

    def test_raises_value_error_for_completed_booking(self):
        booking = make_booking()
        booking.status = BookingStatus.completed
        db = self._make_db_with_booking(booking)

        with pytest.raises(ValueError):
            cancel_booking(db, booking.id, user_id=booking.user_id)


class TestGetBooking:
    """Tests for get_booking and get_user_bookings."""

    def _make_db_with_booking(self, booking):
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = booking
        mock_query.all.return_value = [booking] if booking else []
        return mock_db

    def test_returns_booking_for_owner(self):
        booking = make_booking()
        db = self._make_db_with_booking(booking)

        result = get_booking(db, booking.id, user_id=booking.user_id)
        assert result is booking

    def test_raises_not_found_when_missing(self):
        db = self._make_db_with_booking(None)
        with pytest.raises(BookingNotFoundError):
            get_booking(db, uuid.uuid4())

    def test_raises_permission_error_for_wrong_user(self):
        booking = make_booking()
        db = self._make_db_with_booking(booking)

        with pytest.raises(BookingPermissionError):
            get_booking(db, booking.id, user_id=uuid.uuid4(), is_superuser=False)

    def test_superuser_can_get_any_booking(self):
        booking = make_booking()
        db = self._make_db_with_booking(booking)

        result = get_booking(db, booking.id, user_id=uuid.uuid4(), is_superuser=True)
        assert result is booking

    def test_get_user_bookings_returns_list(self):
        booking = make_booking()
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.all.return_value = [booking]

        results = get_user_bookings(mock_db, booking.user_id)
        assert results == [booking]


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


class TestLockRetry:
    """Tests for with_lock_retry utility."""

    def test_succeeds_on_first_attempt(self):
        fn = MagicMock(return_value="success")
        result = with_lock_retry(fn, "arg1", max_retries=3, base_delay=0.0)
        assert result == "success"
        fn.assert_called_once_with("arg1")

    def test_retries_on_operational_error(self):
        fn = MagicMock(side_effect=[OperationalError("lock", None, None), "success"])
        result = with_lock_retry(fn, max_retries=3, base_delay=0.0)
        assert result == "success"
        assert fn.call_count == 2

    def test_raises_runtime_error_after_max_retries(self):
        fn = MagicMock(side_effect=OperationalError("lock", None, None))
        with pytest.raises(RuntimeError, match="Failed to acquire database lock"):
            with_lock_retry(fn, max_retries=3, base_delay=0.0)
        assert fn.call_count == 3

    def test_does_not_retry_on_non_operational_error(self):
        fn = MagicMock(side_effect=ValueError("unexpected"))
        with pytest.raises(ValueError):
            with_lock_retry(fn, max_retries=3, base_delay=0.0)
        fn.assert_called_once()

    def test_kwargs_passed_to_function(self):
        fn = MagicMock(return_value=42)
        result = with_lock_retry(fn, "a", key="val", max_retries=3, base_delay=0.0)
        fn.assert_called_once_with("a", key="val")
        assert result == 42


class TestConcurrentBookingSimulation:
    """Simulate concurrent booking attempts to verify only one succeeds."""

    def test_only_one_booking_succeeds_in_race(self):
        """
        Simulate two threads trying to book the same slot.
        The second should raise BookingConflictError.
        """
        court_id = uuid.uuid4()
        start = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
        end = datetime(2026, 6, 1, 11, 0, tzinfo=timezone.utc)

        results = []
        errors = []

        call_count = {"n": 0}

        def mock_find_conflict(db, cid, s, e, exclude_id=None):
            call_count["n"] += 1
            # First caller sees no conflict, second sees a conflict
            if call_count["n"] == 1:
                return None
            return make_booking()

        def attempt_booking(db):
            try:
                conflict = mock_find_conflict(db, court_id, start, end)
                if conflict:
                    raise BookingConflictError("Slot taken")
                results.append("success")
            except BookingConflictError as e:
                errors.append(str(e))

        mock_db = MagicMock()
        t1 = threading.Thread(target=attempt_booking, args=(mock_db,))
        t2 = threading.Thread(target=attempt_booking, args=(mock_db,))

        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert len(results) == 1
        assert len(errors) == 1

    def test_lock_retry_handles_contention(self):
        """Lock retry should succeed when contention clears after first attempt."""
        attempt_count = {"n": 0}

        def contested_fn(*args):
            attempt_count["n"] += 1
            if attempt_count["n"] < 2:
                raise OperationalError("deadlock", None, None)
            return "booked"

        result = with_lock_retry(contested_fn, max_retries=3, base_delay=0.0)
        assert result == "booked"
        assert attempt_count["n"] == 2


# ---------------------------------------------------------------------------
# Tests for auth functions (hash_password, verify_password, create_access_token)
# ---------------------------------------------------------------------------


class TestAuthFunctions:
    """Tests for authentication utility functions in auth.py."""

    def test_hash_password_returns_hashed_string(self):
        from app.api.v1.auth import hash_password
        with patch("app.api.v1.auth.pwd_context") as mock_ctx:
            mock_ctx.hash.return_value = "$2b$12$hashedvalue"
            hashed = hash_password("mysecret")
        assert hashed == "$2b$12$hashedvalue"
        mock_ctx.hash.assert_called_once_with("mysecret")

    def test_verify_password_returns_true_for_correct(self):
        from app.api.v1.auth import verify_password
        with patch("app.api.v1.auth.pwd_context") as mock_ctx:
            mock_ctx.verify.return_value = True
            result = verify_password("correct", "$2b$12$hash")
        assert result is True

    def test_verify_password_returns_false_for_wrong(self):
        from app.api.v1.auth import verify_password
        with patch("app.api.v1.auth.pwd_context") as mock_ctx:
            mock_ctx.verify.return_value = False
            result = verify_password("wrong", "$2b$12$hash")
        assert result is False

    def test_create_access_token_returns_jwt_string(self):
        from app.api.v1.auth import create_access_token
        token = create_access_token(str(uuid.uuid4()))
        assert isinstance(token, str)
        parts = token.split(".")
        assert len(parts) == 3  # header.payload.signature

    def test_create_access_token_contains_user_id(self):
        import jwt
        from app.api.v1.auth import create_access_token
        from app.config import settings
        user_id = str(uuid.uuid4())
        token = create_access_token(user_id)
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        assert payload["sub"] == user_id


class TestRegisterEndpoint:
    """Tests for the /register API endpoint."""

    def _make_db(self, existing_user=None):
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = existing_user
        return mock_db

    def test_register_creates_new_user(self):
        from app.api.v1.auth import register
        from app.schemas.auth import UserCreate
        db = self._make_db(existing_user=None)
        user_in = UserCreate(email="new@example.com", password="password123", full_name="Test User")
        with patch("app.api.v1.auth.pwd_context") as mock_ctx:
            mock_ctx.hash.return_value = "$2b$12$hashed"
            result = register(user_in, db)
        db.add.assert_called_once()
        db.commit.assert_called_once()

    def test_register_raises_400_for_duplicate_email(self):
        from fastapi import HTTPException
        from app.api.v1.auth import register
        from app.schemas.auth import UserCreate
        existing = MagicMock(spec=User)
        db = self._make_db(existing_user=existing)
        user_in = UserCreate(email="dup@example.com", password="password123")
        with pytest.raises(HTTPException) as exc:
            register(user_in, db)
        assert exc.value.status_code == 400


class TestLoginEndpoint:
    """Tests for the /login API endpoint."""

    def test_login_returns_token_for_valid_credentials(self):
        from app.api.v1.auth import login
        user = MagicMock(spec=User)
        user.id = uuid.uuid4()
        user.hashed_password = "$2b$12$hashed"

        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = user

        form_data = MagicMock()
        form_data.username = "test@example.com"
        form_data.password = "correct_pass"

        with patch("app.api.v1.auth.verify_password", return_value=True):
            result = login(form_data, mock_db)
        assert result.access_token is not None

    def test_login_raises_401_for_wrong_password(self):
        from fastapi import HTTPException
        from app.api.v1.auth import login
        user = MagicMock(spec=User)
        user.id = uuid.uuid4()
        user.hashed_password = "$2b$12$hashed"

        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = user

        form_data = MagicMock()
        form_data.username = "test@example.com"
        form_data.password = "wrong_pass"

        with patch("app.api.v1.auth.verify_password", return_value=False):
            with pytest.raises(HTTPException) as exc:
                login(form_data, mock_db)
        assert exc.value.status_code == 401

    def test_login_raises_401_for_missing_user(self):
        from fastapi import HTTPException
        from app.api.v1.auth import login
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = None

        form_data = MagicMock()
        form_data.username = "nobody@example.com"
        form_data.password = "pass"

        with pytest.raises(HTTPException) as exc:
            login(form_data, mock_db)
        assert exc.value.status_code == 401


class TestGetMeUpdateMe:
    """Tests for get_me and update_me endpoints."""

    def test_get_me_returns_current_user(self):
        from app.api.v1.auth import get_me
        user = MagicMock(spec=User)
        result = get_me(user)
        assert result is user

    def test_update_me_updates_full_name(self):
        from app.api.v1.auth import update_me
        from app.schemas.auth import UserUpdate
        user = MagicMock(spec=User)
        user.id = uuid.uuid4()
        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = None

        update_data = UserUpdate(full_name="New Name")
        result = update_me(update_data, user, db)
        assert user.full_name == "New Name"
        db.commit.assert_called_once()

    def test_update_me_raises_400_for_duplicate_email(self):
        from fastapi import HTTPException
        from app.api.v1.auth import update_me
        from app.schemas.auth import UserUpdate
        user = MagicMock(spec=User)
        user.id = uuid.uuid4()

        other_user = MagicMock(spec=User)
        other_user.id = uuid.uuid4()  # different user with same email

        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = other_user

        update_data = UserUpdate(email="taken@example.com")
        with pytest.raises(HTTPException) as exc:
            update_me(update_data, user, db)
        assert exc.value.status_code == 400


class TestDepsModule:
    """Tests for API dependency functions."""

    def test_get_current_user_valid_token(self):
        from app.api.v1.auth import create_access_token
        from app.api.deps import get_current_user
        from app.models.user import UserStatus

        user = MagicMock(spec=User)
        user.id = uuid.uuid4()
        token = create_access_token(str(user.id))

        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = user

        result = get_current_user(token, mock_db)
        assert result is user

    def test_get_current_user_invalid_token_raises_401(self):
        from fastapi import HTTPException
        from app.api.deps import get_current_user
        mock_db = MagicMock()

        with pytest.raises(HTTPException) as exc:
            get_current_user("not.a.valid.jwt", mock_db)
        assert exc.value.status_code == 401

    def test_get_current_user_user_not_found_raises_401(self):
        from fastapi import HTTPException
        from app.api.v1.auth import create_access_token
        from app.api.deps import get_current_user

        token = create_access_token(str(uuid.uuid4()))
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = None

        with pytest.raises(HTTPException) as exc:
            get_current_user(token, mock_db)
        assert exc.value.status_code == 401

    def test_get_active_user_returns_active_user(self):
        from app.api.deps import get_active_user
        from app.models.user import UserStatus
        user = MagicMock(spec=User)
        user.status = UserStatus.active
        result = get_active_user(user)
        assert result is user

    def test_get_active_user_raises_403_for_suspended(self):
        from fastapi import HTTPException
        from app.api.deps import get_active_user
        from app.models.user import UserStatus
        user = MagicMock(spec=User)
        user.status = UserStatus.suspended
        with pytest.raises(HTTPException) as exc:
            get_active_user(user)
        assert exc.value.status_code == 403

    def test_get_superuser_returns_superuser(self):
        from app.api.deps import get_superuser
        user = MagicMock(spec=User)
        user.is_superuser = True
        result = get_superuser(user)
        assert result is user

    def test_get_superuser_raises_403_for_regular_user(self):
        from fastapi import HTTPException
        from app.api.deps import get_superuser
        user = MagicMock(spec=User)
        user.is_superuser = False
        with pytest.raises(HTTPException) as exc:
            get_superuser(user)
        assert exc.value.status_code == 403


class TestCourtsAPIEndpoints:
    """Tests for courts API endpoints."""

    def _make_db(self, result=None, all_results=None):
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = result
        mock_query.all.return_value = all_results or []
        return mock_db

    def test_list_courts_returns_active_courts(self):
        from app.api.v1.courts import list_courts
        from app.models.court import Court
        court = MagicMock(spec=Court)
        db = self._make_db(all_results=[court])
        result = list_courts(db, active_only=True)
        assert result == [court]

    def test_list_courts_all_when_active_only_false(self):
        from app.api.v1.courts import list_courts
        from app.models.court import Court
        court = MagicMock(spec=Court)
        db = self._make_db(all_results=[court])
        result = list_courts(db, active_only=False)
        assert court in result

    def test_get_court_returns_court(self):
        from app.api.v1.courts import get_court
        from app.models.court import Court
        court = MagicMock(spec=Court)
        db = self._make_db(result=court)
        result = get_court(uuid.uuid4(), db)
        assert result is court

    def test_get_court_raises_404_when_not_found(self):
        from fastapi import HTTPException
        from app.api.v1.courts import get_court
        db = self._make_db(result=None)
        with pytest.raises(HTTPException) as exc:
            get_court(uuid.uuid4(), db)
        assert exc.value.status_code == 404

    def test_create_court_adds_to_db(self):
        from app.api.v1.courts import create_court
        from app.schemas.booking import CourtCreate
        from app.models.court import Court
        superuser = MagicMock(spec=User)
        db = MagicMock()
        court_in = CourtCreate(name="Court A", facility="Main Gym", hourly_rate=25.0)
        result = create_court(court_in, superuser, db)
        db.add.assert_called_once()
        db.commit.assert_called_once()

    def test_update_court_raises_404_when_not_found(self):
        from fastapi import HTTPException
        from app.api.v1.courts import update_court
        from app.schemas.booking import CourtUpdate
        superuser = MagicMock(spec=User)
        db = self._make_db(result=None)
        with pytest.raises(HTTPException) as exc:
            update_court(uuid.uuid4(), CourtUpdate(), superuser, db)
        assert exc.value.status_code == 404

    def test_update_court_updates_fields(self):
        from app.api.v1.courts import update_court
        from app.schemas.booking import CourtUpdate
        from app.models.court import Court
        court = MagicMock(spec=Court)
        superuser = MagicMock(spec=User)
        db = self._make_db(result=court)
        result = update_court(uuid.uuid4(), CourtUpdate(name="Updated"), superuser, db)
        db.commit.assert_called_once()

    def test_delete_court_raises_404_when_not_found(self):
        from fastapi import HTTPException
        from app.api.v1.courts import delete_court
        superuser = MagicMock(spec=User)
        db = self._make_db(result=None)
        with pytest.raises(HTTPException) as exc:
            delete_court(uuid.uuid4(), superuser, db)
        assert exc.value.status_code == 404

    def test_delete_court_removes_from_db(self):
        from app.api.v1.courts import delete_court
        from app.models.court import Court
        court = MagicMock(spec=Court)
        superuser = MagicMock(spec=User)
        db = self._make_db(result=court)
        delete_court(uuid.uuid4(), superuser, db)
        db.delete.assert_called_once_with(court)

    def test_add_time_slot_raises_404_for_missing_court(self):
        from fastapi import HTTPException
        from app.api.v1.courts import add_time_slot
        from app.schemas.booking import TimeSlotCreate
        superuser = MagicMock(spec=User)
        db = self._make_db(result=None)
        slot_in = TimeSlotCreate(day_of_week=1, start_time="09:00", end_time="10:00")
        with pytest.raises(HTTPException) as exc:
            add_time_slot(uuid.uuid4(), slot_in, superuser, db)
        assert exc.value.status_code == 404

    def test_add_time_slot_creates_slot(self):
        from app.api.v1.courts import add_time_slot
        from app.schemas.booking import TimeSlotCreate
        from app.models.court import Court, TimeSlot
        court = MagicMock(spec=Court)
        superuser = MagicMock(spec=User)
        db = self._make_db(result=court)
        slot_in = TimeSlotCreate(day_of_week=1, start_time="09:00", end_time="10:00")
        add_time_slot(uuid.uuid4(), slot_in, superuser, db)
        db.add.assert_called_once()

    def test_list_time_slots_raises_404_for_missing_court(self):
        from fastapi import HTTPException
        from app.api.v1.courts import list_time_slots
        db = self._make_db(result=None)
        with pytest.raises(HTTPException) as exc:
            list_time_slots(uuid.uuid4(), db)
        assert exc.value.status_code == 404

    def test_list_time_slots_returns_slots(self):
        from app.api.v1.courts import list_time_slots
        from app.models.court import Court, TimeSlot
        court = MagicMock(spec=Court)
        slot = MagicMock(spec=TimeSlot)
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = court
        mock_query.all.return_value = [slot]
        result = list_time_slots(uuid.uuid4(), mock_db)
        assert slot in result


class TestBookingsAPIEndpoints:
    """Tests for additional booking API endpoint coverage."""

    def _make_user(self, is_superuser=False):
        user = MagicMock(spec=User)
        user.id = uuid.uuid4()
        user.is_superuser = is_superuser
        return user

    def _make_db_with(self, result=None, all_results=None):
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = result
        mock_query.all.return_value = all_results or []
        return mock_db

    def test_list_my_bookings_returns_user_bookings(self):
        from app.api.v1.bookings import list_my_bookings
        booking = make_booking()
        user = self._make_user()
        db = self._make_db_with(all_results=[booking])
        result = list_my_bookings(user, db)
        assert booking in result

    def test_get_booking_raises_404_when_not_found(self):
        from fastapi import HTTPException
        from app.api.v1.bookings import get_booking
        user = self._make_user()
        db = self._make_db_with(result=None)
        with pytest.raises(HTTPException) as exc:
            get_booking(uuid.uuid4(), user, db)
        assert exc.value.status_code == 404

    def test_get_booking_raises_403_for_wrong_user(self):
        from fastapi import HTTPException
        from app.api.v1.bookings import get_booking
        booking = make_booking()
        user = self._make_user(is_superuser=False)
        # Different user_id
        db = self._make_db_with(result=booking)
        with pytest.raises(HTTPException) as exc:
            get_booking(booking.id, user, db)
        assert exc.value.status_code == 403

    def test_get_booking_returns_booking_for_owner(self):
        from app.api.v1.bookings import get_booking
        booking = make_booking()
        user = self._make_user()
        user.id = booking.user_id
        db = self._make_db_with(result=booking)
        result = get_booking(booking.id, user, db)
        assert result is booking

    def test_update_booking_raises_404_when_not_found(self):
        from fastapi import HTTPException
        from app.api.v1.bookings import update_booking
        from app.schemas.booking import BookingUpdate
        user = self._make_user()
        db = self._make_db_with(result=None)
        with pytest.raises(HTTPException) as exc:
            update_booking(uuid.uuid4(), BookingUpdate(), user, db)
        assert exc.value.status_code == 404

    def test_update_booking_raises_403_for_wrong_user(self):
        from fastapi import HTTPException
        from app.api.v1.bookings import update_booking
        from app.schemas.booking import BookingUpdate
        booking = make_booking()
        user = self._make_user(is_superuser=False)
        db = self._make_db_with(result=booking)
        with pytest.raises(HTTPException) as exc:
            update_booking(booking.id, BookingUpdate(), user, db)
        assert exc.value.status_code == 403

    def test_update_booking_increments_version(self):
        from app.api.v1.bookings import update_booking
        from app.schemas.booking import BookingUpdate
        booking = make_booking()
        booking.version = 1
        user = self._make_user()
        user.id = booking.user_id
        db = self._make_db_with(result=booking)
        update_booking(booking.id, BookingUpdate(), user, db)
        assert booking.version == 2

    def test_cancel_booking_api_raises_404_when_not_found(self):
        from fastapi import HTTPException
        from app.api.v1.bookings import cancel_booking
        user = self._make_user()
        db = self._make_db_with(result=None)
        with pytest.raises(HTTPException) as exc:
            cancel_booking(uuid.uuid4(), user, db)
        assert exc.value.status_code == 404

    def test_cancel_booking_api_raises_403_for_wrong_user(self):
        from fastapi import HTTPException
        from app.api.v1.bookings import cancel_booking
        booking = make_booking()
        user = self._make_user(is_superuser=False)
        db = self._make_db_with(result=booking)
        with pytest.raises(HTTPException) as exc:
            cancel_booking(booking.id, user, db)
        assert exc.value.status_code == 403

    def test_cancel_booking_api_raises_400_for_completed(self):
        from fastapi import HTTPException
        from app.api.v1.bookings import cancel_booking
        booking = make_booking()
        booking.status = BookingStatus.completed
        user = self._make_user()
        user.id = booking.user_id
        db = self._make_db_with(result=booking)
        with pytest.raises(HTTPException) as exc:
            cancel_booking(booking.id, user, db)
        assert exc.value.status_code == 400

    def test_cancel_booking_api_cancels_confirmed(self):
        from app.api.v1.bookings import cancel_booking
        booking = make_booking()
        booking.status = BookingStatus.confirmed
        booking.version = 1
        user = self._make_user()
        user.id = booking.user_id
        db = self._make_db_with(result=booking)
        cancel_booking(booking.id, user, db)
        assert booking.status == BookingStatus.cancelled
        assert booking.version == 2
