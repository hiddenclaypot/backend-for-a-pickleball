"""
Calendar synchronization service using Nylas SDK v3+.
Pushes booking events to users' connected Google/Outlook/iCloud calendars
and processes inbound webhook notifications from Nylas.
"""
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.models.booking import Booking, BookingStatus
from app.models.user import User

logger = logging.getLogger(__name__)


def _get_nylas_client():
    """Lazily instantiate the Nylas SDK client."""
    try:
        from nylas import Client  # type: ignore
        return Client(settings.NYLAS_API_KEY)
    except ImportError:
        logger.warning("Nylas SDK not installed; calendar sync disabled")
        return None


def push_booking_event(db: Session, booking: Booking) -> str | None:
    """
    Create an event on the user's connected calendar via Nylas.
    Returns the Nylas event ID if successful, None otherwise.
    """
    user: User = booking.user
    if not user.nylas_grant_id or not user.nylas_calendar_id:
        logger.info(
            "User %s has no Nylas grant; skipping calendar push for booking %s",
            user.id,
            booking.id,
        )
        return None

    client = _get_nylas_client()
    if client is None:
        return None

    try:
        event_body = {
            "title": f"Pickleball Court: {booking.court.name}",
            "description": (
                f"Pickleball court booking at {booking.court.facility}.\n"
                f"Booking ID: {booking.id}"
            ),
            "when": {
                "start_time": int(booking.start_time.replace(tzinfo=timezone.utc).timestamp()),
                "end_time": int(booking.end_time.replace(tzinfo=timezone.utc).timestamp()),
            },
            "location": booking.court.facility,
        }

        response = client.events.create(
            user.nylas_grant_id,
            query_params={"calendar_id": user.nylas_calendar_id},
            request_body=event_body,
        )

        nylas_event_id = response.data.id
        booking.nylas_event_id = nylas_event_id
        db.commit()
        logger.info(
            "Pushed Nylas event %s for booking %s (user %s)",
            nylas_event_id,
            booking.id,
            user.id,
        )
        return nylas_event_id

    except Exception as exc:
        logger.error(
            "Failed to push Nylas event for booking %s: %s",
            booking.id,
            exc,
        )
        return None


def delete_booking_event(booking: Booking) -> bool:
    """
    Delete the calendar event associated with a booking when it is cancelled.
    """
    user: User = booking.user
    if not booking.nylas_event_id or not user.nylas_grant_id or not user.nylas_calendar_id:
        return False

    client = _get_nylas_client()
    if client is None:
        return False

    try:
        client.events.destroy(
            user.nylas_grant_id,
            booking.nylas_event_id,
            query_params={"calendar_id": user.nylas_calendar_id},
        )
        logger.info("Deleted Nylas event %s for booking %s", booking.nylas_event_id, booking.id)
        return True
    except Exception as exc:
        logger.error(
            "Failed to delete Nylas event %s for booking %s: %s",
            booking.nylas_event_id,
            booking.id,
            exc,
        )
        return False


def poll_calendar_availability(db: Session, user: User) -> list[dict[str, Any]]:
    """
    Poll Nylas for events on the user's calendar to surface external blocks.
    Returns a list of event dicts with start/end times.
    """
    if not user.nylas_grant_id or not user.nylas_calendar_id:
        return []

    client = _get_nylas_client()
    if client is None:
        return []

    try:
        now_ts = int(datetime.now(tz=timezone.utc).timestamp())
        # Look ahead 30 days
        future_ts = now_ts + 30 * 24 * 3600

        events_response = client.events.list(
            user.nylas_grant_id,
            query_params={
                "calendar_id": user.nylas_calendar_id,
                "start": now_ts,
                "end": future_ts,
                "limit": 100,
            },
        )

        result = []
        for event in events_response.data:
            when = event.when
            result.append(
                {
                    "nylas_event_id": event.id,
                    "title": getattr(event, "title", ""),
                    "start_time": getattr(when, "start_time", None),
                    "end_time": getattr(when, "end_time", None),
                }
            )
        logger.info("Polled %d events for user %s", len(result), user.id)
        return result

    except Exception as exc:
        logger.error("Failed to poll calendar for user %s: %s", user.id, exc)
        return []


def handle_nylas_webhook(payload: dict[str, Any], db: Session) -> None:
    """
    Process inbound Nylas webhook notifications.
    Currently handles event creation/update/deletion that may affect availability.
    """
    event_type = payload.get("type", "")
    data = payload.get("data", {})
    logger.info("Received Nylas webhook: type=%s", event_type)

    # For now, log the notification. Full availability blocking would require
    # correlating Nylas event times against our BookedSlots and marking them
    # as externally blocked — that is handled by the Celery polling task.
    if event_type in ("event.created", "event.updated", "event.deleted"):
        object_data = data.get("object", {})
        logger.info(
            "Nylas calendar event %s: id=%s grant_id=%s",
            event_type,
            object_data.get("id"),
            object_data.get("grant_id"),
        )
