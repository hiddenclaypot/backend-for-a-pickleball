# Build Instructions

You are implementing a project from a specification. Work through each phase sequentially. Commit after each phase. Do NOT skip phases or combine them.

## Full Specification

# Pickleball Court Reservation Backend

A RESTful backend service managing pickleball court reservations, user authentication, calendar synchronization with external providers (Google/Outlook), and recurring payment processing via Stripe.

## Requirements
1.  Users must be able to create accounts, log in via OAuth2, and manage their profile.
2.  Courts must be defined by facility, with specific time slots available for booking.
3.  The system must prevent double-bookings using optimistic locking or database-level row locking during concurrent requests.
4.  Users can sync personal calendars (Google/Outlook) to view availability and block out times.
5.  The system must support recurring payments for memberships via Stripe Billing API.
6.  Failed payment attempts must trigger a retry logic with user notifications.
7.  Calendar synchronization must use webhooks or polling to minimize latency between booking and external calendar updates.
8.  All API endpoints must be versioned (e.g., `/api/v1/`) and authenticated via JWT.

## Tech Stack
-   **Language/Framework:** Python 3.11, FastAPI
-   **Database:** PostgreSQL 15 (with SQLAlchemy ORM)
-   **Async Task Queue:** Celery with Redis (for calendar sync polling and email notifications)
-   **Calendar Integration:** Nylas SDK v3+ (Unified Calendar API for Google/Outlook/iCloud)
-   **Payments:** Stripe SDK (Latest) for Billing Subscriptions and One-time payments
-   **Authentication:** OAuth2 Password Bearer with JWT (PyJWT)
-   **Testing:** Pytest, httpx

## Architecture
The system follows a layered architecture:
1.  **API Layer (FastAPI):** Handles HTTP requests, validates input, manages authentication middleware, and routes to controllers.
2.  **Service Layer:** Contains business logic for booking validation, conflict detection, payment processing orchestration, and calendar sync triggers.
3.  **Data Access Layer (SQLAlchemy):** Manages database transactions, implements locking strategies (`SELECT FOR UPDATE`), and handles schema migrations via Alembic.
4.  **External Integrations:**
    -   **Nylas Service:** Abstracts Google/Outlook APIs to sync availability and push booking events.
    -   **Stripe Service:** Handles subscription creation, webhook processing for payment failures/successes.
5.  **Background Workers (Celery):** Handles asynchronous tasks like polling Nylas for sync status, retrying failed payments, and sending email notifications.

## File Structure
```
project/
├── app/
│   ├── __init__.py
│   ├── main.py
│   ├── config.py
│   ├── database.py
│   ├── models/
│   │   ├── __init__.py
│   │   ├── user.py
│   │   ├── court.py
│   │   ├── booking.py
│   │   └── payment.py
│   ├── schemas/
│   │   ├── __init__.py
│   │   ├── auth.py
│   │   ├── booking.py
│   │   └── calendar.py
│   ├── api/
│   │   ├── deps.py
│   │   ├── v1/
│   │   │   ├── __init__.py
│   │   │   ├── auth.py
│   │   │   ├── courts.py
│   │   │   ├── bookings.py
│   │   │   └── payments.py
│   ├── services/
│   │   ├── __init__.py
│   │   ├── booking_service.py
│   │   ├── calendar_sync_service.py
│   │   └── payment_service.py
│   ├── tasks/
│   │   ├── __init__.py
│   │   └── celery_app.py
│   └── utils/
│       ├── locking.py
│       └── oauth2_handler.py
├── tests/
│   ├── test_booking_concurrency.py
│   ├── test_calendar_sync.py
│   └── test_payments.py
├── alembic/
├── requirements.txt
└── docker-compose.yml
```

## Implementation Notes
-   **Concurrency Control:** Use `SELECT FOR UPDATE` on the booking table rows during reservation creation to prevent race conditions. Implement a retry mechanism if locking fails after N attempts.
    -   *Reference:* https://www.geeksforgeeks.org/dbms/how-to-design-a-database-for-booking-and-reservation-systems/
-   **Calendar Sync:** Use Nylas API v3+ to abstract multiple providers. When a booking is created, push an event to the user's connected calendar via Nylas. Conversely, poll or listen for webhooks from Nylas to update internal availability if external events block time.
    -   *Reference:* https://www.nylas.com/blog/best-calendar-apis/ | https://developers.google.com/workspace/calendar/api/guides/overview
-   **Payment Retry Logic:** Configure Stripe Billing webhook listeners for `invoice.payment_failed`. Implement a retry policy (e.g., 3 attempts over 7 days) with exponential backoff before suspending the user's access.
    -   *Reference:* https://www.chargebee.com/recurring-payments/ | https://stripe.com/billing
-   **OAuth2 Flow:** Store refresh tokens securely in the database (encrypted). Use them to obtain new access tokens for calendar APIs transparently when sync tasks run.
    -   *Reference:* https://www.reddit.com/r/Backend/comments/1f6hk08/im_developing_with_calendar_app_sync_with_google/

## Done Criteria
-   All unit and integration tests pass (coverage > 80%).
-   Concurrent booking requests for the same court/time slot result in one success and clear error messages for others.
-   Calendar sync successfully pushes a test event to Google Calendar via Nylas.
-   Stripe subscription creation succeeds, and simulated payment failure triggers the retry workflow.
-   API documentation (Swagger UI) is available at `/docs` and covers all endpoints.


## Build Phases

Execute these phases IN ORDER. Do not start the next phase until the current phase's exit conditions are met.

### Phase 1: Project Setup & Configuration

**Scope:** Initialize FastAPI project structure, configure PostgreSQL database with SQLAlchemy ORM, set up Celery Redis worker, and install all required dependencies including Stripe SDK and Nylas.

**Files to create/modify:**
- [ ] `requirements.txt`
- [ ] `docker-compose.yml`
- [ ] `app/config.py`
- [ ] `app/database.py`
- [ ] `alembic.ini`

**Exit condition:** All files listed above exist and all validation commands pass.

When this phase is complete, commit with message: "Phase 1: Project Setup & Configuration"

<promise>PHASE_1_COMPLETE</promise>

### Phase 2: Core Models & Database Schema

**Scope:** Define SQLAlchemy models for users, courts, bookings, and payments with proper relationships. Implement Alembic migrations to create tables and set up optimistic locking mechanisms using SELECT FOR UPDATE.

**Files to create/modify:**
- [ ] `app/models/__init__.py`
- [ ] `app/models/user.py`
- [ ] `app/models/court.py`
- [ ] `app/models/booking.py`
- [ ] `app/models/payment.py`
- [ ] `alembic/versions/001_initial_schema.py`

**Validation commands (run these before moving on):**
```bash
python -c 'from app.database import SessionLocal; from app.models.booking import Booking; print("Models loaded successfully")'
```

**Depends on:** Phase(s) 1

**Exit condition:** All files listed above exist and all validation commands pass.

When this phase is complete, commit with message: "Phase 2: Core Models & Database Schema"

<promise>PHASE_2_COMPLETE</promise>

### Phase 3: API Layer & Authentication

**Scope:** Implement FastAPI routes for user authentication (OAuth2 JWT), court management, and booking endpoints. Integrate Nylas SDK for calendar sync triggers and Stripe SDK for payment processing with versioned API paths.

**Files to create/modify:**
- [ ] `app/main.py`
- [ ] `app/api/deps.py`
- [ ] `app/api/v1/__init__.py`
- [ ] `app/api/v1/auth.py`
- [ ] `app/api/v1/courts.py`
- [ ] `app/api/v1/bookings.py`
- [ ] `app/api/v1/payments.py`
- [ ] `app/schemas/__init__.py`

**Validation commands (run these before moving on):**
```bash
python -m pytest tests/test_booking_concurrency.py --tb=short -q
```

**Depends on:** Phase(s) 2

**Exit condition:** All files listed above exist and all validation commands pass.

When this phase is complete, commit with message: "Phase 3: API Layer & Authentication"

<promise>PHASE_3_COMPLETE</promise>

### Phase 4: Service Layer & Background Workers

**Scope:** Implement business logic for conflict detection, payment retry workflows with exponential backoff, and calendar synchronization via Nylas. Configure Celery tasks for polling external calendars and handling Stripe webhooks.

**Files to create/modify:**
- [ ] `app/services/booking_service.py`
- [ ] `app/services/calendar_sync_service.py`
- [ ] `app/services/payment_service.py`
- [ ] `app/tasks/celery_app.py`
- [ ] `app/utils/locking.py`

**Validation commands (run these before moving on):**
```bash
celery -A app.tasks.celery_app worker --loglevel=info & sleep 2 && pkill celery
```

**Depends on:** Phase(s) 3

**Exit condition:** All files listed above exist and all validation commands pass.

When this phase is complete, commit with message: "Phase 4: Service Layer & Background Workers"

<promise>PHASE_4_COMPLETE</promise>

### Phase 5: Testing & Validation

**Scope:** Execute comprehensive integration tests to verify concurrent booking locking, calendar event creation via Nylas, and Stripe payment failure retry logic. Validate Swagger UI documentation coverage.

**Files to create/modify:**
- [ ] `tests/test_booking_concurrency.py`
- [ ] `tests/test_calendar_sync.py`
- [ ] `tests/test_payments.py`

**Validation commands (run these before moving on):**
```bash
python -m pytest --cov=app --cov-report=term-missing -q
```

**Depends on:** Phase(s) 4

**Exit condition:** All files listed above exist and all validation commands pass.

When this phase is complete, commit with message: "Phase 5: Testing & Validation"

<promise>PHASE_5_COMPLETE</promise>

## File Checklist

Verify these files exist before considering the build complete:

- [ ] `__init__.py`
- [ ] `main.py`
- [ ] `config.py`
- [ ] `database.py`
- [ ] `__init__.py`
- [ ] `user.py`
- [ ] `court.py`
- [ ] `booking.py`
- [ ] `payment.py`
- [ ] `__init__.py`
- [ ] `auth.py`
- [ ] `booking.py`
- [ ] `calendar.py`
- [ ] `deps.py`
- [ ] `__init__.py`
- [ ] `auth.py`
- [ ] `courts.py`
- [ ] `bookings.py`
- [ ] `payments.py`
- [ ] `__init__.py`
- [ ] `booking_service.py`
- [ ] `calendar_sync_service.py`
- [ ] `payment_service.py`
- [ ] `__init__.py`
- [ ] `celery_app.py`
- [ ] `locking.py`
- [ ] `oauth2_handler.py`
- [ ] `test_booking_concurrency.py`
- [ ] `test_calendar_sync.py`
- [ ] `test_payments.py`
- [ ] `requirements.txt`
- [ ] `docker-compose.yml`

## Final Validation

Run ALL of these commands and ensure they pass before finishing:

```bash
python -m pytest --tb=short -q
go test ./... -cover
go vet ./...
```

## Completion

When all phases are complete and all validation commands pass, make a final commit summarizing what was built.