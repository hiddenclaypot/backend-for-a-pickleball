"""
Database-level row locking utilities for preventing concurrent double-bookings.
Uses SELECT FOR UPDATE with retry logic on lock contention.
"""
import time
import logging
from contextlib import contextmanager
from typing import Callable, TypeVar

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

T = TypeVar("T")

MAX_LOCK_RETRIES = 3
LOCK_RETRY_BASE_DELAY = 0.1  # seconds


def with_lock_retry(
    fn: Callable[..., T],
    *args,
    max_retries: int = MAX_LOCK_RETRIES,
    base_delay: float = LOCK_RETRY_BASE_DELAY,
    **kwargs,
) -> T:
    """
    Execute a callable that may raise OperationalError due to lock contention.
    Retries up to max_retries times with exponential backoff.
    """
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        try:
            return fn(*args, **kwargs)
        except OperationalError as exc:
            last_exc = exc
            delay = base_delay * (2 ** attempt)
            logger.warning(
                "Lock contention on attempt %d/%d, retrying in %.2fs: %s",
                attempt + 1,
                max_retries,
                delay,
                exc,
            )
            time.sleep(delay)
    raise RuntimeError(
        f"Failed to acquire database lock after {max_retries} attempts"
    ) from last_exc


@contextmanager
def advisory_lock(db: Session, lock_id: int):
    """
    Acquire a PostgreSQL advisory lock for the duration of the context.
    Useful for coarse-grained locking across transactions.
    """
    db.execute(
        # pg_try_advisory_xact_lock is released automatically at transaction end
        f"SELECT pg_advisory_xact_lock({lock_id})"
    )
    try:
        yield
    finally:
        pass  # Advisory xact lock released on transaction commit/rollback
