"""
Celery application and task definitions.

Tasks:
- poll_calendar_for_user: poll Nylas for a single user's calendar events
- poll_all_calendars: periodic task that triggers per-user polls
- retry_failed_payments: periodic task to retry payments whose retry window has arrived
- push_booking_to_calendar: async task triggered on booking creation
- remove_booking_from_calendar: async task triggered on booking cancellation
- send_payment_failure_notification: notify user of a failed payment
"""
import logging

from celery import Celery
from celery.schedules import crontab

from app.config import settings

logger = logging.getLogger(__name__)

celery_app = Celery(
    "pickleball",
    broker=settings.REDIS_URL,
    backend=settings.REDIS_URL,
    include=["app.tasks.celery_app"],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    # Periodic task schedule
    beat_schedule={
        "poll-all-calendars-every-15-min": {
            "task": "app.tasks.celery_app.poll_all_calendars",
            "schedule": crontab(minute="*/15"),
        },
        "retry-failed-payments-hourly": {
            "task": "app.tasks.celery_app.retry_failed_payments",
            "schedule": crontab(minute=0),  # top of every hour
        },
    },
)


# ---------------------------------------------------------------------------
# Calendar tasks
# ---------------------------------------------------------------------------

@celery_app.task(name="app.tasks.celery_app.push_booking_to_calendar", bind=True, max_retries=3)
def push_booking_to_calendar(self, booking_id: str) -> dict:
    """
    Push a newly created booking as an event to the user's connected calendar.
    Retries up to 3 times with exponential backoff on failure.
    """
    import uuid as _uuid
    from app.database import SessionLocal
    from app.models.booking import Booking
    from app.services.calendar_sync_service import push_booking_event

    db = SessionLocal()
    try:
        booking = db.query(Booking).filter(Booking.id == _uuid.UUID(booking_id)).first()
        if booking is None:
            logger.warning("push_booking_to_calendar: booking %s not found", booking_id)
            return {"status": "not_found"}

        nylas_event_id = push_booking_event(db, booking)
        return {"status": "ok", "nylas_event_id": nylas_event_id}
    except Exception as exc:
        logger.error("push_booking_to_calendar failed for %s: %s", booking_id, exc)
        raise self.retry(exc=exc, countdown=2 ** self.request.retries * 30)
    finally:
        db.close()


@celery_app.task(name="app.tasks.celery_app.remove_booking_from_calendar", bind=True, max_retries=3)
def remove_booking_from_calendar(self, booking_id: str) -> dict:
    """Remove the calendar event for a cancelled booking."""
    import uuid as _uuid
    from app.database import SessionLocal
    from app.models.booking import Booking
    from app.services.calendar_sync_service import delete_booking_event

    db = SessionLocal()
    try:
        booking = db.query(Booking).filter(Booking.id == _uuid.UUID(booking_id)).first()
        if booking is None:
            return {"status": "not_found"}

        success = delete_booking_event(booking)
        return {"status": "ok" if success else "skipped"}
    except Exception as exc:
        logger.error("remove_booking_from_calendar failed for %s: %s", booking_id, exc)
        raise self.retry(exc=exc, countdown=2 ** self.request.retries * 30)
    finally:
        db.close()


@celery_app.task(name="app.tasks.celery_app.poll_calendar_for_user", bind=True, max_retries=3)
def poll_calendar_for_user(self, user_id: str) -> dict:
    """Poll Nylas for a single user's upcoming events."""
    import uuid as _uuid
    from app.database import SessionLocal
    from app.models.user import User
    from app.services.calendar_sync_service import poll_calendar_availability

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.id == _uuid.UUID(user_id)).first()
        if user is None:
            return {"status": "not_found"}

        events = poll_calendar_availability(db, user)
        return {"status": "ok", "event_count": len(events)}
    except Exception as exc:
        logger.error("poll_calendar_for_user failed for %s: %s", user_id, exc)
        raise self.retry(exc=exc, countdown=2 ** self.request.retries * 60)
    finally:
        db.close()


@celery_app.task(name="app.tasks.celery_app.poll_all_calendars")
def poll_all_calendars() -> dict:
    """
    Periodic task: enqueue individual poll tasks for all users with Nylas grants.
    """
    from app.database import SessionLocal
    from app.models.user import User

    db = SessionLocal()
    try:
        users = db.query(User).filter(User.nylas_grant_id.isnot(None)).all()
        count = 0
        for user in users:
            poll_calendar_for_user.delay(str(user.id))
            count += 1
        logger.info("Enqueued calendar polls for %d users", count)
        return {"status": "ok", "enqueued": count}
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Payment tasks
# ---------------------------------------------------------------------------

@celery_app.task(name="app.tasks.celery_app.retry_failed_payments")
def retry_failed_payments() -> dict:
    """
    Periodic task: find all payments due for retry and attempt to charge them.
    """
    from app.database import SessionLocal
    from app.services.payment_service import get_payments_due_for_retry, retry_failed_payment

    db = SessionLocal()
    retried = 0
    succeeded = 0
    try:
        payments = get_payments_due_for_retry(db)
        for payment in payments:
            retried += 1
            ok = retry_failed_payment(db, payment)
            if ok:
                succeeded += 1
                send_payment_failure_notification.delay(
                    str(payment.user_id), "payment_recovered", str(payment.id)
                )
            else:
                send_payment_failure_notification.delay(
                    str(payment.user_id), "payment_retry_failed", str(payment.id)
                )
        logger.info("Payment retry run: %d retried, %d succeeded", retried, succeeded)
        return {"status": "ok", "retried": retried, "succeeded": succeeded}
    finally:
        db.close()


@celery_app.task(name="app.tasks.celery_app.send_payment_failure_notification", bind=True, max_retries=3)
def send_payment_failure_notification(self, user_id: str, event: str, payment_id: str) -> dict:
    """
    Send an email/push notification to a user about a payment event.
    Currently logs the notification; plug in an email service as needed.
    """
    import uuid as _uuid
    from app.database import SessionLocal
    from app.models.user import User

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.id == _uuid.UUID(user_id)).first()
        if user is None:
            return {"status": "not_found"}

        # TODO: integrate with an email provider (SendGrid, SES, etc.)
        logger.info(
            "NOTIFICATION [%s] → user %s (%s) for payment %s",
            event,
            user.email,
            user_id,
            payment_id,
        )
        return {"status": "ok", "event": event}
    except Exception as exc:
        logger.error("send_payment_failure_notification failed: %s", exc)
        raise self.retry(exc=exc, countdown=60)
    finally:
        db.close()
