"""OAuth2 token handling utilities for Nylas calendar integration."""
from datetime import datetime, timezone
from typing import Optional

import nylas
from sqlalchemy.orm import Session

from app.config import settings
from app.models.user import User


def get_nylas_client() -> nylas.Client:
    return nylas.Client(api_key=settings.NYLAS_API_KEY, api_uri=settings.NYLAS_API_URI)


def exchange_code_for_grant(code: str, redirect_uri: str) -> dict:
    """Exchange OAuth authorization code for a Nylas grant."""
    client = get_nylas_client()
    token_response = client.auth.exchange_code_for_token(
        request={
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": settings.NYLAS_CLIENT_ID,
        }
    )
    return token_response


def get_primary_calendar(grant_id: str) -> Optional[str]:
    """Return the primary calendar ID for a given Nylas grant."""
    client = get_nylas_client()
    calendars, _ = client.calendars.list(grant_id, query_params={"limit": 5})
    for cal in calendars:
        if getattr(cal, "is_primary", False):
            return cal.id
    if calendars:
        return calendars[0].id
    return None


def store_grant(db: Session, user: User, grant_id: str, calendar_id: Optional[str] = None) -> None:
    user.nylas_grant_id = grant_id
    if calendar_id:
        user.nylas_calendar_id = calendar_id
    db.commit()
    db.refresh(user)
