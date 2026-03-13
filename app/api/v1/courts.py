import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.deps import get_db, CurrentUser, SuperUser
from app.models.court import Court, TimeSlot
from app.schemas.booking import CourtCreate, CourtResponse, CourtUpdate, TimeSlotCreate, TimeSlotResponse

router = APIRouter()


@router.get("/", response_model=list[CourtResponse])
def list_courts(
    db: Annotated[Session, Depends(get_db)],
    active_only: bool = True,
):
    query = db.query(Court)
    if active_only:
        query = query.filter(Court.is_active == True)
    return query.all()


@router.get("/{court_id}", response_model=CourtResponse)
def get_court(court_id: uuid.UUID, db: Annotated[Session, Depends(get_db)]):
    court = db.query(Court).filter(Court.id == court_id).first()
    if not court:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Court not found")
    return court


@router.post("/", response_model=CourtResponse, status_code=status.HTTP_201_CREATED)
def create_court(court_in: CourtCreate, _: SuperUser, db: Annotated[Session, Depends(get_db)]):
    court = Court(**court_in.model_dump())
    db.add(court)
    db.commit()
    db.refresh(court)
    return court


@router.patch("/{court_id}", response_model=CourtResponse)
def update_court(
    court_id: uuid.UUID,
    update_data: CourtUpdate,
    _: SuperUser,
    db: Annotated[Session, Depends(get_db)],
):
    court = db.query(Court).filter(Court.id == court_id).first()
    if not court:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Court not found")
    for field, value in update_data.model_dump(exclude_none=True).items():
        setattr(court, field, value)
    db.commit()
    db.refresh(court)
    return court


@router.delete("/{court_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_court(court_id: uuid.UUID, _: SuperUser, db: Annotated[Session, Depends(get_db)]):
    court = db.query(Court).filter(Court.id == court_id).first()
    if not court:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Court not found")
    db.delete(court)
    db.commit()


@router.post("/{court_id}/time-slots", response_model=TimeSlotResponse, status_code=status.HTTP_201_CREATED)
def add_time_slot(
    court_id: uuid.UUID,
    slot_in: TimeSlotCreate,
    _: SuperUser,
    db: Annotated[Session, Depends(get_db)],
):
    court = db.query(Court).filter(Court.id == court_id).first()
    if not court:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Court not found")
    slot = TimeSlot(court_id=court_id, **slot_in.model_dump())
    db.add(slot)
    db.commit()
    db.refresh(slot)
    return slot


@router.get("/{court_id}/time-slots", response_model=list[TimeSlotResponse])
def list_time_slots(court_id: uuid.UUID, db: Annotated[Session, Depends(get_db)]):
    court = db.query(Court).filter(Court.id == court_id).first()
    if not court:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Court not found")
    return db.query(TimeSlot).filter(TimeSlot.court_id == court_id).all()
