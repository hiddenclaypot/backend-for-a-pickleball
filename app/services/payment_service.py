"""
Payment service: Stripe subscription management, one-time payments, and
failed-payment retry logic with exponential backoff.
"""
import logging
import uuid
from datetime import datetime, timedelta, timezone

import stripe

from sqlalchemy.orm import Session

from app.config import settings
from app.models.payment import Payment, PaymentStatus, Subscription, SubscriptionStatus
from app.models.user import User, UserStatus

logger = logging.getLogger(__name__)

# Retry policy: 3 attempts over 7 days using exponential backoff (1d, 2d, 4d).
MAX_PAYMENT_RETRIES = 3
RETRY_DELAYS_DAYS = [1, 2, 4]


def _stripe_client() -> stripe.StripeClient:
    return stripe.StripeClient(settings.STRIPE_SECRET_KEY)


def _ensure_stripe_customer(db: Session, user: User) -> str:
    """Return existing Stripe customer ID or create a new one."""
    if user.stripe_customer_id:
        return user.stripe_customer_id

    client = _stripe_client()
    customer = client.customers.create(params={"email": user.email})
    user.stripe_customer_id = customer.id
    db.commit()
    logger.info("Created Stripe customer %s for user %s", customer.id, user.id)
    return customer.id


# ---------------------------------------------------------------------------
# Subscription helpers
# ---------------------------------------------------------------------------

def create_subscription(
    db: Session,
    user: User,
    price_id: str,
) -> Subscription:
    """Create a Stripe subscription and persist it locally."""
    customer_id = _ensure_stripe_customer(db, user)
    client = _stripe_client()

    stripe_sub = client.subscriptions.create(
        params={
            "customer": customer_id,
            "items": [{"price": price_id}],
            "payment_behavior": "default_incomplete",
            "expand": ["latest_invoice.payment_intent"],
        }
    )

    subscription = Subscription(
        user_id=user.id,
        stripe_subscription_id=stripe_sub.id,
        stripe_price_id=price_id,
        status=SubscriptionStatus(stripe_sub.status),
    )
    db.add(subscription)
    db.commit()
    db.refresh(subscription)
    logger.info("Created subscription %s for user %s", stripe_sub.id, user.id)
    return subscription


def cancel_subscription(db: Session, subscription: Subscription) -> None:
    """Cancel a Stripe subscription and update local record."""
    if settings.STRIPE_SECRET_KEY:
        client = _stripe_client()
        try:
            client.subscriptions.cancel(subscription.stripe_subscription_id)
        except stripe.StripeError as exc:
            logger.error("Stripe cancel failed for %s: %s", subscription.stripe_subscription_id, exc)
            raise

    subscription.status = SubscriptionStatus.cancelled
    subscription.cancelled_at = datetime.now(tz=timezone.utc)
    db.commit()
    logger.info("Cancelled subscription %s", subscription.stripe_subscription_id)


# ---------------------------------------------------------------------------
# Payment failure / retry workflow
# ---------------------------------------------------------------------------

def handle_payment_failed(
    db: Session,
    stripe_invoice_id: str,
    stripe_subscription_id: str | None,
    failure_message: str | None,
) -> None:
    """
    Called when Stripe fires invoice.payment_failed.
    Records the failure, schedules next retry, and suspends the user if retries exhausted.
    """
    payment = (
        db.query(Payment)
        .filter(Payment.stripe_invoice_id == stripe_invoice_id)
        .first()
    )

    if payment is None:
        # Create a stub payment record so we can track retries.
        # In production, user_id would be resolved via stripe_subscription_id → Subscription.
        logger.warning(
            "No local Payment found for invoice %s; skipping retry tracking",
            stripe_invoice_id,
        )
        if stripe_subscription_id:
            _update_subscription_status(db, stripe_subscription_id, SubscriptionStatus.past_due)
        return

    payment.status = PaymentStatus.failed
    payment.failure_reason = failure_message

    if payment.retry_count < MAX_PAYMENT_RETRIES:
        delay_days = RETRY_DELAYS_DAYS[payment.retry_count]
        payment.next_retry_at = datetime.now(tz=timezone.utc) + timedelta(days=delay_days)
        payment.retry_count += 1
        logger.info(
            "Scheduled payment retry %d/%d for payment %s in %d days",
            payment.retry_count,
            MAX_PAYMENT_RETRIES,
            payment.id,
            delay_days,
        )
    else:
        # Exhausted retries — suspend user access
        payment.next_retry_at = None
        _suspend_user_for_payment(db, payment.user_id)
        logger.warning(
            "Max retries exhausted for payment %s; user %s suspended",
            payment.id,
            payment.user_id,
        )

    if stripe_subscription_id:
        _update_subscription_status(db, stripe_subscription_id, SubscriptionStatus.past_due)

    db.commit()


def handle_payment_succeeded(
    db: Session,
    stripe_invoice_id: str,
    stripe_subscription_id: str | None,
) -> None:
    """
    Called when Stripe fires invoice.payment_succeeded.
    Resets retry counter and reactivates user if previously suspended.
    """
    payment = (
        db.query(Payment)
        .filter(Payment.stripe_invoice_id == stripe_invoice_id)
        .first()
    )
    if payment:
        payment.status = PaymentStatus.succeeded
        payment.retry_count = 0
        payment.next_retry_at = None
        payment.failure_reason = None
        # Reactivate suspended user
        user = db.query(User).filter(User.id == payment.user_id).first()
        if user and user.status == UserStatus.suspended:
            user.status = UserStatus.active
            logger.info("Reactivated user %s after successful payment", user.id)

    if stripe_subscription_id:
        _update_subscription_status(db, stripe_subscription_id, SubscriptionStatus.active)

    db.commit()


def retry_failed_payment(db: Session, payment: Payment) -> bool:
    """
    Attempt to manually retry a failed payment via Stripe.
    Returns True if the retry succeeded immediately.
    """
    if not settings.STRIPE_SECRET_KEY or not payment.stripe_invoice_id:
        return False

    client = _stripe_client()
    try:
        invoice = client.invoices.pay(payment.stripe_invoice_id)
        if invoice.status == "paid":
            payment.status = PaymentStatus.succeeded
            payment.retry_count = 0
            payment.next_retry_at = None
            db.commit()
            logger.info("Manual retry succeeded for payment %s", payment.id)
            return True
    except stripe.StripeError as exc:
        logger.warning("Manual retry failed for payment %s: %s", payment.id, exc)
        payment.retry_count += 1
        if payment.retry_count >= MAX_PAYMENT_RETRIES:
            payment.next_retry_at = None
            _suspend_user_for_payment(db, payment.user_id)
        else:
            delay_days = RETRY_DELAYS_DAYS[min(payment.retry_count, len(RETRY_DELAYS_DAYS) - 1)]
            payment.next_retry_at = datetime.now(tz=timezone.utc) + timedelta(days=delay_days)
        db.commit()
    return False


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _update_subscription_status(
    db: Session, stripe_subscription_id: str, new_status: SubscriptionStatus
) -> None:
    subscription = (
        db.query(Subscription)
        .filter(Subscription.stripe_subscription_id == stripe_subscription_id)
        .first()
    )
    if subscription:
        subscription.status = new_status
        db.commit()


def _suspend_user_for_payment(db: Session, user_id: uuid.UUID) -> None:
    user = db.query(User).filter(User.id == user_id).first()
    if user and user.status == UserStatus.active:
        user.status = UserStatus.suspended
        db.commit()
        logger.warning("Suspended user %s due to payment failure", user_id)


def get_payments_due_for_retry(db: Session) -> list[Payment]:
    """Return all failed payments whose next_retry_at is in the past."""
    now = datetime.now(tz=timezone.utc)
    return (
        db.query(Payment)
        .filter(
            Payment.status == PaymentStatus.failed,
            Payment.next_retry_at <= now,
            Payment.retry_count < MAX_PAYMENT_RETRIES,
        )
        .all()
    )
