from pydantic import BaseModel
from typing import Optional


class CalendarConnectRequest(BaseModel):
    code: str  # OAuth authorization code from Nylas
    redirect_uri: str


class CalendarConnectResponse(BaseModel):
    grant_id: str
    calendar_id: Optional[str]
    message: str


class CalendarEventResponse(BaseModel):
    event_id: str
    title: str
    start_time: str
    end_time: str
    calendar_id: str
    status: Optional[str] = None
