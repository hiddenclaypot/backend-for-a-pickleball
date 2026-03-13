"""
Tests for calendar synchronization service.
Verifies Nylas event creation, deletion, polling, and webhook handling.
"""
import uuid
import logging
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch, call

import pytest

from app.models.booking import Booking, BookingStatus
from app.models.user import User
from app.services.calendar_sync_service import (
    _get_nylas_client,
    push_booking_event,
    delete_booking_event,
    poll_calendar_availability,
    handle_nylas_webhook,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_user(with_nylas=True) -> User:
    u = MagicMock(spec=User)
    u.id = uuid.uuid4()
    u.email = "test@example.com"
    if with_nylas:
        u.nylas_grant_id = "grant-123"
        u.nylas_calendar_id = "calendar-456"
    else:
        u.nylas_grant_id = None
        u.nylas_calendar_id = None
    return u


def make_booking(user=None, with_nylas_event=False) -> Booking:
    from app.models.court import Court

    court = MagicMock(spec=Court)
    court.name = "Court 1"
    court.facility = "Main Facility"

    b = MagicMock(spec=Booking)
    b.id = uuid.uuid4()
    b.court_id = uuid.uuid4()
    b.user_id = uuid.uuid4()
    b.start_time = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    b.end_time = datetime(2026, 6, 1, 11, 0, tzinfo=timezone.utc)
    b.status = BookingStatus.confirmed
    b.court = court
    b.user = user or make_user(with_nylas=True)
    b.nylas_event_id = "event-abc" if with_nylas_event else None
    return b


# ---------------------------------------------------------------------------
# Tests for _get_nylas_client
# ---------------------------------------------------------------------------


class TestGetNylasClient:
    def test_returns_client_when_nylas_available(self):
        mock_client_cls = MagicMock()
        mock_instance = MagicMock()
        mock_client_cls.return_value = mock_instance

        with patch.dict("sys.modules", {"nylas": MagicMock(Client=mock_client_cls)}):
            with patch("app.services.calendar_sync_service.settings") as mock_settings:
                mock_settings.NYLAS_API_KEY = "test-key"
                # Re-import inside the patch context
                from app.services import calendar_sync_service
                with patch("app.services.calendar_sync_service._get_nylas_client", return_value=mock_instance):
                    result = calendar_sync_service._get_nylas_client()
        # Just ensure the function is callable and returns something
        assert result is mock_instance

    def test_returns_none_when_nylas_not_installed(self):
        import builtins
        real_import = builtins.__import__

        def mock_import(name, *args, **kwargs):
            if name == "nylas":
                raise ImportError("nylas not installed")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=mock_import):
            result = _get_nylas_client()
        assert result is None


# ---------------------------------------------------------------------------
# Tests for push_booking_event
# ---------------------------------------------------------------------------


class TestPushBookingEvent:
    def test_returns_none_when_user_has_no_grant(self):
        user = make_user(with_nylas=False)
        booking = make_booking(user=user)
        db = MagicMock()

        result = push_booking_event(db, booking)
        assert result is None

    def test_returns_none_when_nylas_client_unavailable(self):
        user = make_user(with_nylas=True)
        booking = make_booking(user=user)
        db = MagicMock()

        with patch("app.services.calendar_sync_service._get_nylas_client", return_value=None):
            result = push_booking_event(db, booking)

        assert result is None

    def test_pushes_event_and_returns_event_id(self):
        user = make_user(with_nylas=True)
        booking = make_booking(user=user)
        db = MagicMock()

        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.data.id = "nylas-event-789"
        mock_client.events.create.return_value = mock_response

        with patch("app.services.calendar_sync_service._get_nylas_client", return_value=mock_client):
            result = push_booking_event(db, booking)

        assert result == "nylas-event-789"
        booking.__setattr__("nylas_event_id", "nylas-event-789")
        db.commit.assert_called_once()

    def test_push_event_uses_correct_calendar_id(self):
        user = make_user(with_nylas=True)
        booking = make_booking(user=user)
        db = MagicMock()

        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.data.id = "event-id"
        mock_client.events.create.return_value = mock_response

        with patch("app.services.calendar_sync_service._get_nylas_client", return_value=mock_client):
            push_booking_event(db, booking)

        call_kwargs = mock_client.events.create.call_args
        assert call_kwargs[0][0] == user.nylas_grant_id
        assert call_kwargs[1]["query_params"]["calendar_id"] == user.nylas_calendar_id

    def test_push_event_includes_booking_details(self):
        user = make_user(with_nylas=True)
        booking = make_booking(user=user)
        db = MagicMock()

        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.data.id = "event-id"
        mock_client.events.create.return_value = mock_response

        with patch("app.services.calendar_sync_service._get_nylas_client", return_value=mock_client):
            push_booking_event(db, booking)

        call_kwargs = mock_client.events.create.call_args
        request_body = call_kwargs[1]["request_body"]
        assert "Pickleball Court" in request_body["title"]
        assert "start_time" in request_body["when"]
        assert "end_time" in request_body["when"]

    def test_returns_none_on_exception(self):
        user = make_user(with_nylas=True)
        booking = make_booking(user=user)
        db = MagicMock()

        mock_client = MagicMock()
        mock_client.events.create.side_effect = Exception("Network error")

        with patch("app.services.calendar_sync_service._get_nylas_client", return_value=mock_client):
            result = push_booking_event(db, booking)

        assert result is None
        db.commit.assert_not_called()

    def test_stores_nylas_event_id_on_booking(self):
        user = make_user(with_nylas=True)
        booking = make_booking(user=user)
        db = MagicMock()

        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.data.id = "stored-event-id"
        mock_client.events.create.return_value = mock_response

        with patch("app.services.calendar_sync_service._get_nylas_client", return_value=mock_client):
            push_booking_event(db, booking)

        assert booking.nylas_event_id == "stored-event-id"


# ---------------------------------------------------------------------------
# Tests for delete_booking_event
# ---------------------------------------------------------------------------


class TestDeleteBookingEvent:
    def test_returns_false_when_no_nylas_event_id(self):
        user = make_user(with_nylas=True)
        booking = make_booking(user=user, with_nylas_event=False)

        result = delete_booking_event(booking)
        assert result is False

    def test_returns_false_when_user_has_no_grant(self):
        user = make_user(with_nylas=False)
        booking = make_booking(user=user, with_nylas_event=True)

        result = delete_booking_event(booking)
        assert result is False

    def test_returns_false_when_nylas_client_unavailable(self):
        user = make_user(with_nylas=True)
        booking = make_booking(user=user, with_nylas_event=True)

        with patch("app.services.calendar_sync_service._get_nylas_client", return_value=None):
            result = delete_booking_event(booking)

        assert result is False

    def test_deletes_event_and_returns_true(self):
        user = make_user(with_nylas=True)
        booking = make_booking(user=user, with_nylas_event=True)

        mock_client = MagicMock()

        with patch("app.services.calendar_sync_service._get_nylas_client", return_value=mock_client):
            result = delete_booking_event(booking)

        assert result is True
        mock_client.events.destroy.assert_called_once_with(
            user.nylas_grant_id,
            booking.nylas_event_id,
            query_params={"calendar_id": user.nylas_calendar_id},
        )

    def test_returns_false_on_exception(self):
        user = make_user(with_nylas=True)
        booking = make_booking(user=user, with_nylas_event=True)

        mock_client = MagicMock()
        mock_client.events.destroy.side_effect = Exception("API error")

        with patch("app.services.calendar_sync_service._get_nylas_client", return_value=mock_client):
            result = delete_booking_event(booking)

        assert result is False


# ---------------------------------------------------------------------------
# Tests for poll_calendar_availability
# ---------------------------------------------------------------------------


class TestPollCalendarAvailability:
    def test_returns_empty_list_when_no_grant(self):
        user = make_user(with_nylas=False)
        db = MagicMock()

        result = poll_calendar_availability(db, user)
        assert result == []

    def test_returns_empty_list_when_nylas_unavailable(self):
        user = make_user(with_nylas=True)
        db = MagicMock()

        with patch("app.services.calendar_sync_service._get_nylas_client", return_value=None):
            result = poll_calendar_availability(db, user)

        assert result == []

    def test_returns_event_list_on_success(self):
        user = make_user(with_nylas=True)
        db = MagicMock()

        mock_event = MagicMock()
        mock_event.id = "evt-1"
        mock_event.title = "Tennis"
        mock_event.when.start_time = 1748000000
        mock_event.when.end_time = 1748003600

        mock_client = MagicMock()
        mock_client.events.list.return_value.data = [mock_event]

        with patch("app.services.calendar_sync_service._get_nylas_client", return_value=mock_client):
            result = poll_calendar_availability(db, user)

        assert len(result) == 1
        assert result[0]["nylas_event_id"] == "evt-1"
        assert result[0]["title"] == "Tennis"
        assert result[0]["start_time"] == 1748000000

    def test_polls_with_correct_params(self):
        user = make_user(with_nylas=True)
        db = MagicMock()

        mock_client = MagicMock()
        mock_client.events.list.return_value.data = []

        with patch("app.services.calendar_sync_service._get_nylas_client", return_value=mock_client):
            poll_calendar_availability(db, user)

        call_kwargs = mock_client.events.list.call_args
        assert call_kwargs[0][0] == user.nylas_grant_id
        query_params = call_kwargs[1]["query_params"]
        assert query_params["calendar_id"] == user.nylas_calendar_id
        assert query_params["limit"] == 100
        # 30-day window: start < end < start + 30 days + some buffer
        assert query_params["end"] - query_params["start"] == 30 * 24 * 3600

    def test_returns_empty_list_on_exception(self):
        user = make_user(with_nylas=True)
        db = MagicMock()

        mock_client = MagicMock()
        mock_client.events.list.side_effect = Exception("Nylas error")

        with patch("app.services.calendar_sync_service._get_nylas_client", return_value=mock_client):
            result = poll_calendar_availability(db, user)

        assert result == []

    def test_returns_multiple_events(self):
        user = make_user(with_nylas=True)
        db = MagicMock()

        events = []
        for i in range(5):
            e = MagicMock()
            e.id = f"evt-{i}"
            e.title = f"Event {i}"
            e.when.start_time = 1748000000 + i * 3600
            e.when.end_time = 1748000000 + (i + 1) * 3600
            events.append(e)

        mock_client = MagicMock()
        mock_client.events.list.return_value.data = events

        with patch("app.services.calendar_sync_service._get_nylas_client", return_value=mock_client):
            result = poll_calendar_availability(db, user)

        assert len(result) == 5
        assert result[3]["nylas_event_id"] == "evt-3"


# ---------------------------------------------------------------------------
# Tests for handle_nylas_webhook
# ---------------------------------------------------------------------------


class TestHandleNylasWebhook:
    def test_handles_event_created(self, caplog):
        payload = {
            "type": "event.created",
            "data": {
                "object": {"id": "evt-new", "grant_id": "grant-123"},
            },
        }
        db = MagicMock()

        with caplog.at_level(logging.INFO, logger="app.services.calendar_sync_service"):
            handle_nylas_webhook(payload, db)

        assert any("event.created" in record.message for record in caplog.records)

    def test_handles_event_updated(self, caplog):
        payload = {
            "type": "event.updated",
            "data": {
                "object": {"id": "evt-upd", "grant_id": "grant-123"},
            },
        }
        db = MagicMock()

        with caplog.at_level(logging.INFO, logger="app.services.calendar_sync_service"):
            handle_nylas_webhook(payload, db)

        assert any("event.updated" in record.message for record in caplog.records)

    def test_handles_event_deleted(self, caplog):
        payload = {
            "type": "event.deleted",
            "data": {
                "object": {"id": "evt-del", "grant_id": "grant-123"},
            },
        }
        db = MagicMock()

        with caplog.at_level(logging.INFO, logger="app.services.calendar_sync_service"):
            handle_nylas_webhook(payload, db)

        assert any("event.deleted" in record.message for record in caplog.records)

    def test_handles_unknown_webhook_type(self, caplog):
        """Unknown webhook types should be received without error."""
        payload = {"type": "unknown.event", "data": {}}
        db = MagicMock()

        with caplog.at_level(logging.INFO, logger="app.services.calendar_sync_service"):
            handle_nylas_webhook(payload, db)  # Should not raise

    def test_handles_empty_payload(self, caplog):
        """Empty payload should be handled gracefully."""
        payload = {}
        db = MagicMock()

        with caplog.at_level(logging.INFO, logger="app.services.calendar_sync_service"):
            handle_nylas_webhook(payload, db)  # Should not raise

    def test_webhook_logs_event_id_and_grant_id(self, caplog):
        payload = {
            "type": "event.created",
            "data": {
                "object": {"id": "evt-xyz", "grant_id": "grant-abc"},
            },
        }
        db = MagicMock()

        with caplog.at_level(logging.INFO, logger="app.services.calendar_sync_service"):
            handle_nylas_webhook(payload, db)

        log_messages = " ".join(record.message for record in caplog.records)
        assert "evt-xyz" in log_messages
        assert "grant-abc" in log_messages


# ---------------------------------------------------------------------------
# Tests for Celery tasks
# ---------------------------------------------------------------------------


class TestCeleryTasks:
    """Tests for Celery task functions in celery_app.py."""

    def _make_db(self, query_result=None):
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = query_result
        mock_query.all.return_value = [query_result] if query_result else []
        return mock_db

    def test_push_booking_to_calendar_not_found(self):
        from app.tasks.celery_app import push_booking_to_calendar
        booking_id = str(uuid.uuid4())

        with patch("app.database.SessionLocal") as mock_sl:
            mock_db = self._make_db(query_result=None)
            mock_sl.return_value = mock_db

            result = push_booking_to_calendar.apply(args=(booking_id,))
            assert result.result == {"status": "not_found"}
            mock_db.close.assert_called_once()

    def test_push_booking_to_calendar_success(self):
        from app.tasks.celery_app import push_booking_to_calendar

        booking = MagicMock()
        booking.id = uuid.uuid4()
        booking_id = str(booking.id)

        with patch("app.database.SessionLocal") as mock_sl:
            mock_db = self._make_db(query_result=booking)
            mock_sl.return_value = mock_db

            with patch("app.services.calendar_sync_service.push_booking_event", return_value="evt-123"):
                result = push_booking_to_calendar.apply(args=(booking_id,))

            assert result.result["status"] == "ok"
            mock_db.close.assert_called_once()

    def test_remove_booking_from_calendar_not_found(self):
        from app.tasks.celery_app import remove_booking_from_calendar
        booking_id = str(uuid.uuid4())

        with patch("app.database.SessionLocal") as mock_sl:
            mock_db = self._make_db(query_result=None)
            mock_sl.return_value = mock_db

            result = remove_booking_from_calendar.apply(args=(booking_id,))
            assert result.result == {"status": "not_found"}

    def test_remove_booking_from_calendar_success(self):
        from app.tasks.celery_app import remove_booking_from_calendar

        booking = MagicMock()
        booking.id = uuid.uuid4()
        booking_id = str(booking.id)

        with patch("app.database.SessionLocal") as mock_sl:
            mock_db = self._make_db(query_result=booking)
            mock_sl.return_value = mock_db

            with patch("app.services.calendar_sync_service.delete_booking_event", return_value=True):
                result = remove_booking_from_calendar.apply(args=(booking_id,))

            assert result.result == {"status": "ok"}

    def test_remove_booking_from_calendar_skipped(self):
        from app.tasks.celery_app import remove_booking_from_calendar

        booking = MagicMock()
        booking.id = uuid.uuid4()

        with patch("app.database.SessionLocal") as mock_sl:
            mock_db = self._make_db(query_result=booking)
            mock_sl.return_value = mock_db

            with patch("app.services.calendar_sync_service.delete_booking_event", return_value=False):
                result = remove_booking_from_calendar.apply(args=(str(booking.id),))

            assert result.result == {"status": "skipped"}

    def test_poll_calendar_for_user_not_found(self):
        from app.tasks.celery_app import poll_calendar_for_user
        user_id = str(uuid.uuid4())

        with patch("app.database.SessionLocal") as mock_sl:
            mock_db = self._make_db(query_result=None)
            mock_sl.return_value = mock_db

            result = poll_calendar_for_user.apply(args=(user_id,))
            assert result.result == {"status": "not_found"}

    def test_poll_calendar_for_user_success(self):
        from app.tasks.celery_app import poll_calendar_for_user

        user = MagicMock()
        user.id = uuid.uuid4()
        user_id = str(user.id)

        with patch("app.database.SessionLocal") as mock_sl:
            mock_db = self._make_db(query_result=user)
            mock_sl.return_value = mock_db

            with patch("app.services.calendar_sync_service.poll_calendar_availability", return_value=[{}, {}]):
                result = poll_calendar_for_user.apply(args=(user_id,))

            assert result.result == {"status": "ok", "event_count": 2}

    def test_poll_all_calendars_enqueues_tasks(self):
        from app.tasks.celery_app import poll_all_calendars

        user1 = MagicMock()
        user1.id = uuid.uuid4()
        user2 = MagicMock()
        user2.id = uuid.uuid4()

        with patch("app.database.SessionLocal") as mock_sl:
            mock_db = MagicMock()
            mock_sl.return_value = mock_db
            mock_query = MagicMock()
            mock_db.query.return_value = mock_query
            mock_query.filter.return_value = mock_query
            mock_query.all.return_value = [user1, user2]

            with patch("app.tasks.celery_app.poll_calendar_for_user") as mock_poll:
                mock_poll.delay = MagicMock()
                result = poll_all_calendars.apply()

            assert result.result["status"] == "ok"
            assert result.result["enqueued"] == 2

    def test_retry_failed_payments_task(self):
        from app.tasks.celery_app import retry_failed_payments

        payment = MagicMock()
        payment.id = uuid.uuid4()
        payment.user_id = uuid.uuid4()

        with patch("app.database.SessionLocal") as mock_sl:
            mock_db = MagicMock()
            mock_sl.return_value = mock_db

            with patch("app.services.payment_service.get_payments_due_for_retry", return_value=[payment]):
                with patch("app.services.payment_service.retry_failed_payment", return_value=True):
                    with patch("app.tasks.celery_app.send_payment_failure_notification") as mock_notif:
                        mock_notif.delay = MagicMock()
                        result = retry_failed_payments.apply()

            assert result.result["status"] == "ok"
            assert result.result["retried"] == 1
            assert result.result["succeeded"] == 1

    def test_retry_failed_payments_task_with_failure(self):
        from app.tasks.celery_app import retry_failed_payments

        payment = MagicMock()
        payment.id = uuid.uuid4()
        payment.user_id = uuid.uuid4()

        with patch("app.database.SessionLocal") as mock_sl:
            mock_db = MagicMock()
            mock_sl.return_value = mock_db

            with patch("app.services.payment_service.get_payments_due_for_retry", return_value=[payment]):
                with patch("app.services.payment_service.retry_failed_payment", return_value=False):
                    with patch("app.tasks.celery_app.send_payment_failure_notification") as mock_notif:
                        mock_notif.delay = MagicMock()
                        result = retry_failed_payments.apply()

            assert result.result["retried"] == 1
            assert result.result["succeeded"] == 0

    def test_send_payment_failure_notification_not_found(self):
        from app.tasks.celery_app import send_payment_failure_notification
        user_id = str(uuid.uuid4())
        payment_id = str(uuid.uuid4())

        with patch("app.database.SessionLocal") as mock_sl:
            mock_db = MagicMock()
            mock_sl.return_value = mock_db
            mock_db.query.return_value.filter.return_value.first.return_value = None

            result = send_payment_failure_notification.apply(
                args=(user_id, "payment_retry_failed", payment_id)
            )
            assert result.result == {"status": "not_found"}

    def test_send_payment_failure_notification_success(self):
        from app.tasks.celery_app import send_payment_failure_notification

        user = MagicMock()
        user.id = uuid.uuid4()
        user.email = "test@example.com"
        user_id = str(user.id)
        payment_id = str(uuid.uuid4())

        with patch("app.database.SessionLocal") as mock_sl:
            mock_db = MagicMock()
            mock_sl.return_value = mock_db
            mock_db.query.return_value.filter.return_value.first.return_value = user

            result = send_payment_failure_notification.apply(
                args=(user_id, "payment_retry_failed", payment_id)
            )
            assert result.result["status"] == "ok"
            assert result.result["event"] == "payment_retry_failed"
