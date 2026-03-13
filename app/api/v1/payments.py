import uuid
from typing import Annotated

import stripe
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.api.deps import get_db, CurrentUser
from app.config import settings
from app.models.payment import Payment, PaymentStatus, Subscription, SubscriptionStatus
from app.models.user import User
from app.schemas.booking import PaymentResponse, SubscriptionCreate, SubscriptionResponse

router = APIRouter()


def _get_stripe_client() -> stripe.StripeClient:
    return stripe.StripeClient(settings.STRIPE_SECRET_KEY)


@router.get("/", response_model=list[PaymentResponse])
def list_payments(current_user: CurrentUser, db: Annotated[Session, Depends(get_db)]):
    return db.query(Payment).filter(Payment.user_id == current_user.id).all()


@router.get("/{payment_id}", response_model=PaymentResponse)
def get_payment(
    payment_id: uuid.UUID,
    current_user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
):
    payment = db.query(Payment).filter(Payment.id == payment_id).first()
    if not payment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")
    if payment.user_id != current_user.id and not current_user.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")
    return payment


@router.post("/subscriptions", response_model=SubscriptionResponse, status_code=status.HTTP_201_CREATED)
def create_subscription(
    sub_in: SubscriptionCreate,
    current_user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
):
    if not settings.STRIPE_SECRET_KEY:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment service not configured",
        )

    client = _get_stripe_client()

    # Ensure Stripe customer exists
    if not current_user.stripe_customer_id:
        customer = client.customers.create(params={"email": current_user.email})
        current_user.stripe_customer_id = customer.id
        db.commit()

    try:
        stripe_sub = client.subscriptions.create(
            params={
                "customer": current_user.stripe_customer_id,
                "items": [{"price": sub_in.price_id}],
                "payment_behavior": "default_incomplete",
                "expand": ["latest_invoice.payment_intent"],
            }
        )
    except stripe.StripeError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e.user_message),
        )

    subscription = Subscription(
        user_id=current_user.id,
        stripe_subscription_id=stripe_sub.id,
        stripe_price_id=sub_in.price_id,
        status=SubscriptionStatus(stripe_sub.status),
    )
    db.add(subscription)
    db.commit()
    db.refresh(subscription)
    return subscription


@router.get("/subscriptions", response_model=list[SubscriptionResponse])
def list_subscriptions(current_user: CurrentUser, db: Annotated[Session, Depends(get_db)]):
    return db.query(Subscription).filter(Subscription.user_id == current_user.id).all()


@router.delete("/subscriptions/{subscription_id}", status_code=status.HTTP_204_NO_CONTENT)
def cancel_subscription(
    subscription_id: uuid.UUID,
    current_user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
):
    subscription = db.query(Subscription).filter(Subscription.id == subscription_id).first()
    if not subscription:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subscription not found")
    if subscription.user_id != current_user.id and not current_user.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

    if settings.STRIPE_SECRET_KEY:
        client = _get_stripe_client()
        try:
            client.subscriptions.cancel(subscription.stripe_subscription_id)
        except stripe.StripeError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e.user_message))

    subscription.status = SubscriptionStatus.cancelled
    db.commit()


@router.post("/webhook", status_code=status.HTTP_200_OK)
async def stripe_webhook(request: Request, db: Annotated[Session, Depends(get_db)]):
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")

    if not settings.STRIPE_WEBHOOK_SECRET:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook secret not configured",
        )

    try:
        event = stripe.Webhook.construct_event(payload, sig_header, settings.STRIPE_WEBHOOK_SECRET)
    except (stripe.SignatureVerificationError, ValueError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid webhook signature")

    event_type = event["type"]

    if event_type == "invoice.payment_failed":
        invoice = event["data"]["object"]
        stripe_sub_id = invoice.get("subscription")
        if stripe_sub_id:
            subscription = (
                db.query(Subscription)
                .filter(Subscription.stripe_subscription_id == stripe_sub_id)
                .first()
            )
            if subscription:
                subscription.status = SubscriptionStatus.past_due
                db.commit()

        payment = (
            db.query(Payment)
            .filter(Payment.stripe_invoice_id == invoice.get("id"))
            .first()
        )
        if payment:
            payment.status = PaymentStatus.failed
            payment.failure_reason = invoice.get("last_payment_error", {}).get("message")
            db.commit()

    elif event_type == "invoice.payment_succeeded":
        invoice = event["data"]["object"]
        stripe_sub_id = invoice.get("subscription")
        if stripe_sub_id:
            subscription = (
                db.query(Subscription)
                .filter(Subscription.stripe_subscription_id == stripe_sub_id)
                .first()
            )
            if subscription:
                subscription.status = SubscriptionStatus.active
                db.commit()

        payment = (
            db.query(Payment)
            .filter(Payment.stripe_invoice_id == invoice.get("id"))
            .first()
        )
        if payment:
            payment.status = PaymentStatus.succeeded
            db.commit()

    elif event_type == "customer.subscription.deleted":
        stripe_sub = event["data"]["object"]
        subscription = (
            db.query(Subscription)
            .filter(Subscription.stripe_subscription_id == stripe_sub["id"])
            .first()
        )
        if subscription:
            subscription.status = SubscriptionStatus.cancelled
            db.commit()

    return {"status": "ok"}
