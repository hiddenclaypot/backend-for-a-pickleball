"""
Tests for payment service: Stripe subscription management, payment failure
retry logic, exponential backoff, and user suspension.
"""
import uuid
import logging
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, AsyncMock, patch, call

import pytest
import stripe

from app.models.payment import Payment, PaymentStatus, Subscription, SubscriptionStatus
from app.models.user import User, UserStatus
from app.services.payment_service import (
    MAX_PAYMENT_RETRIES,
    RETRY_DELAYS_DAYS,
    _ensure_stripe_customer,
    _update_subscription_status,
    _suspend_user_for_payment,
    create_subscription,
    cancel_subscription,
    handle_payment_failed,
    handle_payment_succeeded,
    retry_failed_payment,
    get_payments_due_for_retry,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_user(status=UserStatus.active, stripe_customer_id=None) -> MagicMock:
    u = MagicMock(spec=User)
    u.id = uuid.uuid4()
    u.email = "user@example.com"
    u.status = status
    u.stripe_customer_id = stripe_customer_id
    return u


def make_payment(
    status=PaymentStatus.failed,
    retry_count=0,
    stripe_invoice_id="inv_123",
    user_id=None,
) -> MagicMock:
    p = MagicMock(spec=Payment)
    p.id = uuid.uuid4()
    p.user_id = user_id or uuid.uuid4()
    p.status = status
    p.retry_count = retry_count
    p.stripe_invoice_id = stripe_invoice_id
    p.next_retry_at = None
    p.failure_reason = None
    return p


def make_subscription(stripe_subscription_id="sub_123") -> MagicMock:
    s = MagicMock(spec=Subscription)
    s.id = uuid.uuid4()
    s.stripe_subscription_id = stripe_subscription_id
    s.status = SubscriptionStatus.active
    s.cancelled_at = None
    return s


def make_db(query_results: dict | None = None) -> MagicMock:
    """Create a mock DB session with configurable query results."""
    db = MagicMock()
    mock_query = MagicMock()
    db.query.return_value = mock_query
    mock_query.filter.return_value = mock_query

    if query_results:
        mock_query.first.side_effect = list(query_results.values())
    else:
        mock_query.first.return_value = None

    mock_query.all.return_value = []
    return db


# ---------------------------------------------------------------------------
# Tests for _ensure_stripe_customer
# ---------------------------------------------------------------------------


class TestEnsureStripeCustomer:
    def test_returns_existing_customer_id_without_api_call(self):
        user = make_user(stripe_customer_id="cus_existing")
        db = make_db()

        with patch("app.services.payment_service._stripe_client") as mock_client_fn:
            result = _ensure_stripe_customer(db, user)

        assert result == "cus_existing"
        mock_client_fn.assert_not_called()

    def test_creates_new_customer_when_none_exists(self):
        user = make_user(stripe_customer_id=None)
        db = make_db()

        mock_client = MagicMock()
        mock_customer = MagicMock()
        mock_customer.id = "cus_new"
        mock_client.customers.create.return_value = mock_customer

        with patch("app.services.payment_service._stripe_client", return_value=mock_client):
            result = _ensure_stripe_customer(db, user)

        assert result == "cus_new"
        assert user.stripe_customer_id == "cus_new"
        db.commit.assert_called_once()
        mock_client.customers.create.assert_called_once_with(params={"email": user.email})


# ---------------------------------------------------------------------------
# Tests for _suspend_user_for_payment
# ---------------------------------------------------------------------------


class TestSuspendUserForPayment:
    def test_suspends_active_user(self):
        user = make_user(status=UserStatus.active)
        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = user

        _suspend_user_for_payment(db, user.id)

        assert user.status == UserStatus.suspended
        db.commit.assert_called_once()

    def test_does_not_suspend_already_suspended_user(self):
        user = make_user(status=UserStatus.suspended)
        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = user

        _suspend_user_for_payment(db, user.id)

        # Status should remain suspended (no double-suspend)
        assert user.status == UserStatus.suspended

    def test_handles_user_not_found(self):
        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = None

        # Should not raise
        _suspend_user_for_payment(db, uuid.uuid4())


# ---------------------------------------------------------------------------
# Tests for _update_subscription_status
# ---------------------------------------------------------------------------


class TestUpdateSubscriptionStatus:
    def test_updates_existing_subscription_status(self):
        subscription = make_subscription("sub_abc")
        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = subscription

        _update_subscription_status(db, "sub_abc", SubscriptionStatus.past_due)

        assert subscription.status == SubscriptionStatus.past_due
        db.commit.assert_called_once()

    def test_handles_subscription_not_found(self):
        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = None

        # Should not raise
        _update_subscription_status(db, "sub_missing", SubscriptionStatus.cancelled)


# ---------------------------------------------------------------------------
# Tests for handle_payment_failed
# ---------------------------------------------------------------------------


class TestHandlePaymentFailed:
    def _make_db_with_payment(self, payment=None, subscription=None):
        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        # Return payment on first call, subscription on subsequent calls
        mock_query.first.side_effect = [payment, subscription]
        return db

    def test_sets_payment_status_to_failed(self):
        payment = make_payment(retry_count=0)
        db = self._make_db_with_payment(payment=payment)

        handle_payment_failed(db, payment.stripe_invoice_id, None, "Card declined")

        assert payment.status == PaymentStatus.failed
        assert payment.failure_reason == "Card declined"

    def test_schedules_retry_on_first_failure(self):
        payment = make_payment(retry_count=0)
        db = self._make_db_with_payment(payment=payment)

        before = datetime.now(tz=timezone.utc)
        handle_payment_failed(db, payment.stripe_invoice_id, None, "Insufficient funds")
        after = datetime.now(tz=timezone.utc)

        assert payment.retry_count == 1
        expected_delay = timedelta(days=RETRY_DELAYS_DAYS[0])
        assert payment.next_retry_at >= before + expected_delay
        assert payment.next_retry_at <= after + expected_delay + timedelta(seconds=5)

    def test_schedules_retry_on_second_failure(self):
        payment = make_payment(retry_count=1)
        db = self._make_db_with_payment(payment=payment)

        handle_payment_failed(db, payment.stripe_invoice_id, None, "Card expired")

        assert payment.retry_count == 2
        expected_days = RETRY_DELAYS_DAYS[1]
        # next_retry_at should be ~2 days from now
        expected = datetime.now(tz=timezone.utc) + timedelta(days=expected_days)
        assert abs((payment.next_retry_at - expected).total_seconds()) < 10

    def test_suspends_user_after_max_retries(self):
        user_id = uuid.uuid4()
        payment = make_payment(retry_count=MAX_PAYMENT_RETRIES, user_id=user_id)
        payment.next_retry_at = None

        user = make_user(status=UserStatus.active)
        user.id = user_id

        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        # Return payment first, then user when looking up for suspension
        mock_query.first.side_effect = [payment, user]

        handle_payment_failed(db, payment.stripe_invoice_id, None, "Declined")

        assert payment.next_retry_at is None
        assert user.status == UserStatus.suspended

    def test_updates_subscription_status_to_past_due(self):
        payment = make_payment(retry_count=0)
        subscription = make_subscription("sub_xyz")

        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.side_effect = [payment, subscription]

        handle_payment_failed(db, payment.stripe_invoice_id, "sub_xyz", "Error")

        assert subscription.status == SubscriptionStatus.past_due

    def test_handles_missing_payment_gracefully(self):
        """No local payment record — should not raise, just logs warning."""
        subscription = make_subscription("sub_xyz")

        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.side_effect = [None, subscription]

        # Should not raise
        handle_payment_failed(db, "inv_unknown", "sub_xyz", "error")

        assert subscription.status == SubscriptionStatus.past_due

    def test_commits_to_db(self):
        payment = make_payment(retry_count=0)
        db = self._make_db_with_payment(payment=payment)

        handle_payment_failed(db, payment.stripe_invoice_id, None, "Declined")

        db.commit.assert_called()

    def test_retry_delays_use_exponential_backoff(self):
        """Verify RETRY_DELAYS_DAYS grows exponentially."""
        assert len(RETRY_DELAYS_DAYS) == MAX_PAYMENT_RETRIES
        for i in range(1, len(RETRY_DELAYS_DAYS)):
            assert RETRY_DELAYS_DAYS[i] > RETRY_DELAYS_DAYS[i - 1]


# ---------------------------------------------------------------------------
# Tests for handle_payment_succeeded
# ---------------------------------------------------------------------------


class TestHandlePaymentSucceeded:
    def _make_db_with_payment_and_user(self, payment=None, user=None, subscription=None):
        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.side_effect = [payment, user, subscription]
        return db

    def test_resets_retry_count_and_marks_succeeded(self):
        payment = make_payment(status=PaymentStatus.failed, retry_count=2)
        user = make_user(status=UserStatus.active)
        user.id = payment.user_id
        db = self._make_db_with_payment_and_user(payment=payment, user=user)

        handle_payment_succeeded(db, payment.stripe_invoice_id, None)

        assert payment.status == PaymentStatus.succeeded
        assert payment.retry_count == 0
        assert payment.next_retry_at is None
        assert payment.failure_reason is None

    def test_reactivates_suspended_user(self):
        payment = make_payment(status=PaymentStatus.failed, retry_count=3)
        user = make_user(status=UserStatus.suspended)
        user.id = payment.user_id
        db = self._make_db_with_payment_and_user(payment=payment, user=user)

        handle_payment_succeeded(db, payment.stripe_invoice_id, None)

        assert user.status == UserStatus.active

    def test_does_not_modify_active_user_status(self):
        payment = make_payment(status=PaymentStatus.failed, retry_count=1)
        user = make_user(status=UserStatus.active)
        user.id = payment.user_id
        db = self._make_db_with_payment_and_user(payment=payment, user=user)

        handle_payment_succeeded(db, payment.stripe_invoice_id, None)

        assert user.status == UserStatus.active  # unchanged

    def test_updates_subscription_to_active(self):
        payment = make_payment()
        user = make_user()
        user.id = payment.user_id
        subscription = make_subscription("sub_789")
        db = self._make_db_with_payment_and_user(payment=payment, user=user, subscription=subscription)

        handle_payment_succeeded(db, payment.stripe_invoice_id, "sub_789")

        assert subscription.status == SubscriptionStatus.active

    def test_handles_missing_payment_gracefully(self):
        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = None

        # Should not raise
        handle_payment_succeeded(db, "inv_unknown", None)

    def test_commits_to_db(self):
        payment = make_payment()
        user = make_user()
        user.id = payment.user_id
        db = self._make_db_with_payment_and_user(payment=payment, user=user)

        handle_payment_succeeded(db, payment.stripe_invoice_id, None)

        db.commit.assert_called()


# ---------------------------------------------------------------------------
# Tests for retry_failed_payment
# ---------------------------------------------------------------------------


class TestRetryFailedPayment:
    def test_returns_false_when_no_stripe_key(self):
        payment = make_payment()
        db = MagicMock()

        with patch("app.services.payment_service.settings") as mock_settings:
            mock_settings.STRIPE_SECRET_KEY = None
            result = retry_failed_payment(db, payment)

        assert result is False

    def test_returns_false_when_no_invoice_id(self):
        payment = make_payment(stripe_invoice_id=None)
        db = MagicMock()

        with patch("app.services.payment_service.settings") as mock_settings:
            mock_settings.STRIPE_SECRET_KEY = "sk_test_123"
            result = retry_failed_payment(db, payment)

        assert result is False

    def test_returns_true_on_successful_retry(self):
        payment = make_payment(retry_count=1)
        db = MagicMock()

        mock_client = MagicMock()
        mock_invoice = MagicMock()
        mock_invoice.status = "paid"
        mock_client.invoices.pay.return_value = mock_invoice

        with patch("app.services.payment_service._stripe_client", return_value=mock_client):
            with patch("app.services.payment_service.settings") as mock_settings:
                mock_settings.STRIPE_SECRET_KEY = "sk_test_123"
                result = retry_failed_payment(db, payment)

        assert result is True
        assert payment.status == PaymentStatus.succeeded
        assert payment.retry_count == 0
        assert payment.next_retry_at is None
        db.commit.assert_called()

    def test_returns_false_and_schedules_next_retry_on_stripe_error(self):
        payment = make_payment(retry_count=0)
        db = MagicMock()

        mock_client = MagicMock()
        mock_client.invoices.pay.side_effect = stripe.StripeError("Card declined")

        user = make_user(status=UserStatus.active)
        user.id = payment.user_id
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = user

        with patch("app.services.payment_service._stripe_client", return_value=mock_client):
            with patch("app.services.payment_service.settings") as mock_settings:
                mock_settings.STRIPE_SECRET_KEY = "sk_test_123"
                result = retry_failed_payment(db, payment)

        assert result is False
        assert payment.retry_count == 1
        assert payment.next_retry_at is not None

    def test_suspends_user_when_max_retries_exceeded_on_retry(self):
        user_id = uuid.uuid4()
        payment = make_payment(retry_count=MAX_PAYMENT_RETRIES - 1, user_id=user_id)

        user = make_user(status=UserStatus.active)
        user.id = user_id

        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = user

        mock_client = MagicMock()
        mock_client.invoices.pay.side_effect = stripe.StripeError("Failed")

        with patch("app.services.payment_service._stripe_client", return_value=mock_client):
            with patch("app.services.payment_service.settings") as mock_settings:
                mock_settings.STRIPE_SECRET_KEY = "sk_test_123"
                retry_failed_payment(db, payment)

        assert payment.next_retry_at is None
        assert user.status == UserStatus.suspended


# ---------------------------------------------------------------------------
# Tests for create_subscription
# ---------------------------------------------------------------------------


class TestCreateSubscription:
    def test_creates_subscription_and_persists_locally(self):
        user = make_user(stripe_customer_id="cus_abc")
        db = MagicMock()

        mock_stripe_sub = MagicMock()
        mock_stripe_sub.id = "sub_new"
        mock_stripe_sub.status = "active"

        mock_client = MagicMock()
        mock_client.subscriptions.create.return_value = mock_stripe_sub

        with patch("app.services.payment_service._stripe_client", return_value=mock_client):
            with patch("app.services.payment_service._ensure_stripe_customer", return_value="cus_abc"):
                result = create_subscription(db, user, "price_monthly")

        db.add.assert_called_once()
        db.commit.assert_called()
        # The added object should be a Subscription
        added = db.add.call_args[0][0]
        assert added.stripe_subscription_id == "sub_new"
        assert added.stripe_price_id == "price_monthly"

    def test_calls_stripe_with_correct_params(self):
        user = make_user(stripe_customer_id="cus_abc")
        db = MagicMock()

        mock_stripe_sub = MagicMock()
        mock_stripe_sub.id = "sub_xyz"
        mock_stripe_sub.status = "incomplete"

        mock_client = MagicMock()
        mock_client.subscriptions.create.return_value = mock_stripe_sub

        with patch("app.services.payment_service._stripe_client", return_value=mock_client):
            with patch("app.services.payment_service._ensure_stripe_customer", return_value="cus_abc"):
                create_subscription(db, user, "price_xyz")

        call_params = mock_client.subscriptions.create.call_args[1]["params"]
        assert call_params["customer"] == "cus_abc"
        assert call_params["items"][0]["price"] == "price_xyz"


# ---------------------------------------------------------------------------
# Tests for cancel_subscription
# ---------------------------------------------------------------------------


class TestCancelSubscription:
    def test_cancels_subscription_via_stripe(self):
        subscription = make_subscription("sub_cancel_me")
        db = MagicMock()

        mock_client = MagicMock()

        with patch("app.services.payment_service._stripe_client", return_value=mock_client):
            with patch("app.services.payment_service.settings") as mock_settings:
                mock_settings.STRIPE_SECRET_KEY = "sk_test_123"
                cancel_subscription(db, subscription)

        mock_client.subscriptions.cancel.assert_called_once_with("sub_cancel_me")
        assert subscription.status == SubscriptionStatus.cancelled
        assert subscription.cancelled_at is not None
        db.commit.assert_called_once()

    def test_sets_cancelled_at_timestamp(self):
        subscription = make_subscription("sub_ts")
        db = MagicMock()

        before = datetime.now(tz=timezone.utc)

        with patch("app.services.payment_service._stripe_client") as mock_client_fn:
            mock_client_fn.return_value = MagicMock()
            with patch("app.services.payment_service.settings") as mock_settings:
                mock_settings.STRIPE_SECRET_KEY = "sk_test_123"
                cancel_subscription(db, subscription)

        after = datetime.now(tz=timezone.utc)
        assert before <= subscription.cancelled_at <= after

    def test_raises_on_stripe_error(self):
        subscription = make_subscription("sub_err")
        db = MagicMock()

        mock_client = MagicMock()
        mock_client.subscriptions.cancel.side_effect = stripe.StripeError("Not found")

        with patch("app.services.payment_service._stripe_client", return_value=mock_client):
            with patch("app.services.payment_service.settings") as mock_settings:
                mock_settings.STRIPE_SECRET_KEY = "sk_test_123"
                with pytest.raises(stripe.StripeError):
                    cancel_subscription(db, subscription)


# ---------------------------------------------------------------------------
# Tests for get_payments_due_for_retry
# ---------------------------------------------------------------------------


class TestGetPaymentsDueForRetry:
    def test_returns_payments_past_retry_time(self):
        past_payment = make_payment(
            status=PaymentStatus.failed,
            retry_count=1,
        )
        past_payment.next_retry_at = datetime.now(tz=timezone.utc) - timedelta(hours=1)

        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.all.return_value = [past_payment]

        results = get_payments_due_for_retry(db)

        assert len(results) == 1
        assert results[0] is past_payment

    def test_returns_empty_when_no_payments_due(self):
        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.all.return_value = []

        results = get_payments_due_for_retry(db)
        assert results == []

    def test_queries_correct_payment_status(self):
        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.all.return_value = []

        get_payments_due_for_retry(db)

        # Verify Payment model is queried
        db.query.assert_called_once_with(Payment)


# ---------------------------------------------------------------------------
# Integration-style: Payment failure retry workflow
# ---------------------------------------------------------------------------


class TestPaymentRetryWorkflow:
    """End-to-end workflow tests for the retry logic."""

    def _make_db_chain(self, *returns):
        """DB that returns each value in sequence from first()."""
        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.side_effect = list(returns)
        return db

    def test_full_retry_workflow_suspends_user_after_max_failures(self):
        """Simulate payment failures leading to user suspension.

        handle_payment_failed suspends when retry_count >= MAX_PAYMENT_RETRIES.
        Each call increments retry_count first, so suspension fires when the
        incoming retry_count already equals MAX_PAYMENT_RETRIES.
        """
        user_id = uuid.uuid4()
        user = make_user(status=UserStatus.active)
        user.id = user_id

        # Calls with retry_count=0,1,2 each schedule a future retry
        for i in range(MAX_PAYMENT_RETRIES):
            payment = make_payment(retry_count=i, user_id=user_id)
            db = self._make_db_chain(payment)
            handle_payment_failed(db, payment.stripe_invoice_id, None, "Declined")
            assert payment.retry_count == i + 1
            assert payment.next_retry_at is not None

        # Final call with retry_count already at MAX_PAYMENT_RETRIES → suspend
        payment = make_payment(retry_count=MAX_PAYMENT_RETRIES, user_id=user_id)
        db = self._make_db_chain(payment, user)
        handle_payment_failed(db, payment.stripe_invoice_id, None, "Declined")
        assert payment.next_retry_at is None
        assert user.status == UserStatus.suspended

    def test_payment_success_after_failure_reactivates_user(self):
        """Successful payment after suspension should reactivate the user."""
        user_id = uuid.uuid4()
        payment = make_payment(status=PaymentStatus.failed, retry_count=3, user_id=user_id)
        user = make_user(status=UserStatus.suspended)
        user.id = user_id

        db = self._make_db_chain(payment, user)
        handle_payment_succeeded(db, payment.stripe_invoice_id, None)

        assert user.status == UserStatus.active
        assert payment.retry_count == 0

    def test_retry_delays_grow_with_backoff(self):
        """Each failure should schedule a longer delay than the previous."""
        delays = []
        for i in range(MAX_PAYMENT_RETRIES - 1):
            payment = make_payment(retry_count=i)
            db = MagicMock()
            mock_query = MagicMock()
            db.query.return_value = mock_query
            mock_query.filter.return_value = mock_query
            mock_query.first.return_value = payment

            before = datetime.now(tz=timezone.utc)
            handle_payment_failed(db, payment.stripe_invoice_id, None, "error")
            delay = payment.next_retry_at - before
            delays.append(delay.total_seconds())

        # Each delay should be strictly greater than the previous
        for i in range(1, len(delays)):
            assert delays[i] > delays[i - 1]


# ---------------------------------------------------------------------------
# Tests for Payments API endpoints
# ---------------------------------------------------------------------------


class TestPaymentsAPIEndpoints:
    """Tests for the payments API router endpoints."""

    def _make_user(self, is_superuser=False, stripe_customer_id=None):
        from app.models.user import User
        user = MagicMock(spec=User)
        user.id = uuid.uuid4()
        user.email = "user@example.com"
        user.is_superuser = is_superuser
        user.stripe_customer_id = stripe_customer_id
        return user

    def _make_db(self, result=None, all_results=None):
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = result
        mock_query.all.return_value = all_results or []
        return mock_db

    def test_list_payments_returns_user_payments(self):
        from app.api.v1.payments import list_payments
        user = self._make_user()
        payment = make_payment(user_id=user.id)
        db = self._make_db(all_results=[payment])
        result = list_payments(user, db)
        assert payment in result

    def test_get_payment_raises_404_when_not_found(self):
        from fastapi import HTTPException
        from app.api.v1.payments import get_payment
        user = self._make_user()
        db = self._make_db(result=None)
        with pytest.raises(HTTPException) as exc:
            get_payment(uuid.uuid4(), user, db)
        assert exc.value.status_code == 404

    def test_get_payment_raises_403_for_wrong_user(self):
        from fastapi import HTTPException
        from app.api.v1.payments import get_payment
        user = self._make_user(is_superuser=False)
        payment = make_payment()
        payment.user_id = uuid.uuid4()  # different user
        db = self._make_db(result=payment)
        with pytest.raises(HTTPException) as exc:
            get_payment(payment.id, user, db)
        assert exc.value.status_code == 403

    def test_get_payment_returns_payment_for_owner(self):
        from app.api.v1.payments import get_payment
        user = self._make_user()
        payment = make_payment(user_id=user.id)
        payment.user_id = user.id
        db = self._make_db(result=payment)
        result = get_payment(payment.id, user, db)
        assert result is payment

    def test_get_payment_superuser_can_access_any(self):
        from app.api.v1.payments import get_payment
        user = self._make_user(is_superuser=True)
        payment = make_payment()
        payment.user_id = uuid.uuid4()
        db = self._make_db(result=payment)
        result = get_payment(payment.id, user, db)
        assert result is payment

    def test_create_subscription_raises_503_when_no_stripe_key(self):
        from fastapi import HTTPException
        from app.api.v1.payments import create_subscription
        from app.schemas.booking import SubscriptionCreate
        user = self._make_user()
        db = self._make_db()
        sub_in = SubscriptionCreate(price_id="price_monthly")
        with patch("app.api.v1.payments.settings") as mock_settings:
            mock_settings.STRIPE_SECRET_KEY = None
            with pytest.raises(HTTPException) as exc:
                create_subscription(sub_in, user, db)
        assert exc.value.status_code == 503

    def test_create_subscription_success(self):
        from app.api.v1.payments import create_subscription
        from app.schemas.booking import SubscriptionCreate
        user = self._make_user(stripe_customer_id="cus_existing")
        db = self._make_db()

        mock_stripe_sub = MagicMock()
        mock_stripe_sub.id = "sub_new"
        mock_stripe_sub.status = "active"
        mock_client = MagicMock()
        mock_client.subscriptions.create.return_value = mock_stripe_sub

        sub_in = SubscriptionCreate(price_id="price_monthly")
        with patch("app.api.v1.payments.settings") as mock_settings:
            mock_settings.STRIPE_SECRET_KEY = "sk_test_123"
            with patch("app.api.v1.payments._get_stripe_client", return_value=mock_client):
                create_subscription(sub_in, user, db)

        db.add.assert_called_once()
        db.commit.assert_called()

    def test_create_subscription_creates_customer_when_missing(self):
        from app.api.v1.payments import create_subscription
        from app.schemas.booking import SubscriptionCreate
        user = self._make_user(stripe_customer_id=None)
        db = self._make_db()

        mock_customer = MagicMock()
        mock_customer.id = "cus_new"
        mock_stripe_sub = MagicMock()
        mock_stripe_sub.id = "sub_created"
        mock_stripe_sub.status = "incomplete"
        mock_client = MagicMock()
        mock_client.customers.create.return_value = mock_customer
        mock_client.subscriptions.create.return_value = mock_stripe_sub

        sub_in = SubscriptionCreate(price_id="price_test")
        with patch("app.api.v1.payments.settings") as mock_settings:
            mock_settings.STRIPE_SECRET_KEY = "sk_test_123"
            with patch("app.api.v1.payments._get_stripe_client", return_value=mock_client):
                create_subscription(sub_in, user, db)

        assert user.stripe_customer_id == "cus_new"

    def test_create_subscription_raises_400_on_stripe_error(self):
        from fastapi import HTTPException
        import stripe as stripe_lib
        from app.api.v1.payments import create_subscription
        from app.schemas.booking import SubscriptionCreate
        user = self._make_user(stripe_customer_id="cus_abc")
        db = self._make_db()

        class _TestStripeError(stripe_lib.StripeError):
            @property
            def user_message(self):
                return "Card declined"

        mock_client = MagicMock()
        mock_client.subscriptions.create.side_effect = _TestStripeError()

        sub_in = SubscriptionCreate(price_id="price_test")
        with patch("app.api.v1.payments.settings") as mock_settings:
            mock_settings.STRIPE_SECRET_KEY = "sk_test_123"
            with patch("app.api.v1.payments._get_stripe_client", return_value=mock_client):
                with pytest.raises(HTTPException) as exc:
                    create_subscription(sub_in, user, db)
        assert exc.value.status_code == 400

    def test_list_subscriptions_returns_user_subs(self):
        from app.api.v1.payments import list_subscriptions
        user = self._make_user()
        sub = make_subscription()
        db = self._make_db(all_results=[sub])
        result = list_subscriptions(user, db)
        assert sub in result

    def test_cancel_subscription_raises_404_when_not_found(self):
        from fastapi import HTTPException
        from app.api.v1.payments import cancel_subscription
        user = self._make_user()
        db = self._make_db(result=None)
        with pytest.raises(HTTPException) as exc:
            cancel_subscription(uuid.uuid4(), user, db)
        assert exc.value.status_code == 404

    def test_cancel_subscription_raises_403_for_wrong_user(self):
        from fastapi import HTTPException
        from app.api.v1.payments import cancel_subscription
        user = self._make_user(is_superuser=False)
        sub = make_subscription()
        sub.user_id = uuid.uuid4()  # different user
        db = self._make_db(result=sub)
        with pytest.raises(HTTPException) as exc:
            cancel_subscription(sub.id, user, db)
        assert exc.value.status_code == 403

    def test_cancel_subscription_success(self):
        from app.api.v1.payments import cancel_subscription
        from app.models.payment import SubscriptionStatus
        user = self._make_user()
        sub = make_subscription()
        sub.user_id = user.id
        db = self._make_db(result=sub)

        mock_client = MagicMock()
        with patch("app.api.v1.payments.settings") as mock_settings:
            mock_settings.STRIPE_SECRET_KEY = "sk_test_123"
            with patch("app.api.v1.payments._get_stripe_client", return_value=mock_client):
                cancel_subscription(sub.id, user, db)

        assert sub.status == SubscriptionStatus.cancelled
        db.commit.assert_called()

    def test_cancel_subscription_without_stripe_key(self):
        from app.api.v1.payments import cancel_subscription
        from app.models.payment import SubscriptionStatus
        user = self._make_user()
        sub = make_subscription()
        sub.user_id = user.id
        db = self._make_db(result=sub)

        with patch("app.api.v1.payments.settings") as mock_settings:
            mock_settings.STRIPE_SECRET_KEY = None
            cancel_subscription(sub.id, user, db)

        assert sub.status == SubscriptionStatus.cancelled


class TestStripeWebhook:
    """Tests for the Stripe webhook endpoint."""

    def _make_request(self, body: bytes, sig: str = "test-sig"):
        from fastapi import Request
        mock_request = MagicMock(spec=Request)
        mock_request.body = MagicMock(return_value=body)
        mock_request.headers = {"stripe-signature": sig}
        return mock_request

    def _make_db_with_returns(self, *returns):
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.side_effect = list(returns)
        return mock_db

    @pytest.mark.asyncio
    async def test_webhook_raises_503_when_no_secret(self):
        from fastapi import HTTPException
        from app.api.v1.payments import stripe_webhook
        mock_request = MagicMock()
        mock_request.body = AsyncMock(return_value=b"payload")
        mock_request.headers = {"stripe-signature": "sig"}
        db = MagicMock()

        with patch("app.api.v1.payments.settings") as mock_settings:
            mock_settings.STRIPE_WEBHOOK_SECRET = None
            with pytest.raises(HTTPException) as exc:
                await stripe_webhook(mock_request, db)
        assert exc.value.status_code == 503

    @pytest.mark.asyncio
    async def test_webhook_raises_400_for_invalid_signature(self):
        from fastapi import HTTPException
        import stripe as stripe_lib
        from app.api.v1.payments import stripe_webhook
        mock_request = MagicMock()
        mock_request.body = AsyncMock(return_value=b"payload")
        mock_request.headers = {"stripe-signature": "bad-sig"}
        db = MagicMock()

        with patch("app.api.v1.payments.settings") as mock_settings:
            mock_settings.STRIPE_WEBHOOK_SECRET = "whsec_test"
            with patch("stripe.Webhook.construct_event", side_effect=stripe_lib.SignatureVerificationError("bad", "sig")):
                with pytest.raises(HTTPException) as exc:
                    await stripe_webhook(mock_request, db)
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_webhook_handles_payment_failed_event(self):
        from app.api.v1.payments import stripe_webhook
        from app.models.payment import PaymentStatus, SubscriptionStatus
        subscription = make_subscription("sub_123")
        payment = make_payment(stripe_invoice_id="inv_123")

        mock_event = {
            "type": "invoice.payment_failed",
            "data": {
                "object": {
                    "id": "inv_123",
                    "subscription": "sub_123",
                    "last_payment_error": {"message": "Declined"},
                }
            },
        }

        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.side_effect = [subscription, payment]

        mock_request = MagicMock()
        mock_request.body = AsyncMock(return_value=b"payload")
        mock_request.headers = {"stripe-signature": "sig"}

        with patch("app.api.v1.payments.settings") as mock_settings:
            mock_settings.STRIPE_WEBHOOK_SECRET = "whsec_test"
            with patch("stripe.Webhook.construct_event", return_value=mock_event):
                result = await stripe_webhook(mock_request, db)

        assert result == {"status": "ok"}
        assert subscription.status == SubscriptionStatus.past_due
        assert payment.status == PaymentStatus.failed

    @pytest.mark.asyncio
    async def test_webhook_handles_payment_succeeded_event(self):
        from app.api.v1.payments import stripe_webhook
        from app.models.payment import PaymentStatus, SubscriptionStatus
        subscription = make_subscription("sub_456")
        payment = make_payment(stripe_invoice_id="inv_456", status=PaymentStatus.failed)

        mock_event = {
            "type": "invoice.payment_succeeded",
            "data": {
                "object": {
                    "id": "inv_456",
                    "subscription": "sub_456",
                }
            },
        }

        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.side_effect = [subscription, payment]

        mock_request = MagicMock()
        mock_request.body = AsyncMock(return_value=b"payload")
        mock_request.headers = {"stripe-signature": "sig"}

        with patch("app.api.v1.payments.settings") as mock_settings:
            mock_settings.STRIPE_WEBHOOK_SECRET = "whsec_test"
            with patch("stripe.Webhook.construct_event", return_value=mock_event):
                result = await stripe_webhook(mock_request, db)

        assert result == {"status": "ok"}
        assert subscription.status == SubscriptionStatus.active
        assert payment.status == PaymentStatus.succeeded

    @pytest.mark.asyncio
    async def test_webhook_handles_subscription_deleted_event(self):
        from app.api.v1.payments import stripe_webhook
        from app.models.payment import SubscriptionStatus
        subscription = make_subscription("sub_del")

        mock_event = {
            "type": "customer.subscription.deleted",
            "data": {
                "object": {"id": "sub_del"},
            },
        }

        db = MagicMock()
        mock_query = MagicMock()
        db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = subscription

        mock_request = MagicMock()
        mock_request.body = AsyncMock(return_value=b"payload")
        mock_request.headers = {"stripe-signature": "sig"}

        with patch("app.api.v1.payments.settings") as mock_settings:
            mock_settings.STRIPE_WEBHOOK_SECRET = "whsec_test"
            with patch("stripe.Webhook.construct_event", return_value=mock_event):
                result = await stripe_webhook(mock_request, db)

        assert result == {"status": "ok"}
        assert subscription.status == SubscriptionStatus.cancelled

    @pytest.mark.asyncio
    async def test_webhook_handles_unknown_event_type(self):
        from app.api.v1.payments import stripe_webhook
        mock_event = {"type": "unknown.event", "data": {"object": {}}}

        db = MagicMock()
        mock_request = MagicMock()
        mock_request.body = AsyncMock(return_value=b"payload")
        mock_request.headers = {"stripe-signature": "sig"}

        with patch("app.api.v1.payments.settings") as mock_settings:
            mock_settings.STRIPE_WEBHOOK_SECRET = "whsec_test"
            with patch("stripe.Webhook.construct_event", return_value=mock_event):
                result = await stripe_webhook(mock_request, db)

        assert result == {"status": "ok"}


# ---------------------------------------------------------------------------
# Tests for oauth2_handler utility
# ---------------------------------------------------------------------------


class TestOAuth2Handler:
    """Tests for oauth2_handler.py utility functions."""

    def test_exchange_code_for_grant_calls_nylas(self):
        from app.utils import oauth2_handler
        mock_client = MagicMock()
        mock_response = {"grant_id": "grant-abc", "access_token": "tok-xyz"}
        mock_client.auth.exchange_code_for_token.return_value = mock_response

        with patch.object(oauth2_handler, "get_nylas_client", return_value=mock_client):
            result = oauth2_handler.exchange_code_for_grant("auth-code", "https://redirect.uri")

        assert result == mock_response
        mock_client.auth.exchange_code_for_token.assert_called_once()

    def test_get_primary_calendar_returns_primary(self):
        from app.utils import oauth2_handler
        primary_cal = MagicMock()
        primary_cal.id = "cal-primary"
        primary_cal.is_primary = True

        other_cal = MagicMock()
        other_cal.id = "cal-other"
        other_cal.is_primary = False

        mock_client = MagicMock()
        mock_client.calendars.list.return_value = ([primary_cal, other_cal], None)

        with patch.object(oauth2_handler, "get_nylas_client", return_value=mock_client):
            result = oauth2_handler.get_primary_calendar("grant-123")

        assert result == "cal-primary"

    def test_get_primary_calendar_falls_back_to_first(self):
        from app.utils import oauth2_handler
        cal = MagicMock()
        cal.id = "cal-first"
        cal.is_primary = False

        mock_client = MagicMock()
        mock_client.calendars.list.return_value = ([cal], None)

        with patch.object(oauth2_handler, "get_nylas_client", return_value=mock_client):
            result = oauth2_handler.get_primary_calendar("grant-123")

        assert result == "cal-first"

    def test_get_primary_calendar_returns_none_when_no_calendars(self):
        from app.utils import oauth2_handler
        mock_client = MagicMock()
        mock_client.calendars.list.return_value = ([], None)

        with patch.object(oauth2_handler, "get_nylas_client", return_value=mock_client):
            result = oauth2_handler.get_primary_calendar("grant-123")

        assert result is None

    def test_store_grant_updates_user_and_commits(self):
        from app.utils import oauth2_handler
        user = MagicMock()
        db = MagicMock()

        oauth2_handler.store_grant(db, user, "grant-xyz", "cal-xyz")

        assert user.nylas_grant_id == "grant-xyz"
        assert user.nylas_calendar_id == "cal-xyz"
        db.commit.assert_called_once()
        db.refresh.assert_called_once_with(user)

    def test_store_grant_without_calendar_id(self):
        from app.utils import oauth2_handler
        user = MagicMock()
        db = MagicMock()

        oauth2_handler.store_grant(db, user, "grant-xyz")

        assert user.nylas_grant_id == "grant-xyz"
        # calendar_id should NOT be set when not provided
        db.commit.assert_called_once()

    def test_get_nylas_client_returns_client_instance(self):
        from app.utils import oauth2_handler
        mock_nylas = MagicMock()
        mock_client_instance = MagicMock()
        mock_nylas.Client.return_value = mock_client_instance

        with patch.dict("sys.modules", {"nylas": mock_nylas}):
            with patch("app.utils.oauth2_handler.settings") as mock_settings:
                mock_settings.NYLAS_API_KEY = "key-abc"
                mock_settings.NYLAS_API_URI = "https://api.nylas.com"
                # Re-invoke via the actual module function
                import importlib
                import app.utils.oauth2_handler as oh
                with patch("app.utils.oauth2_handler.nylas", mock_nylas):
                    client = oh.get_nylas_client()
                    assert client is not None
