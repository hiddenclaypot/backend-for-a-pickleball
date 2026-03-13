from fastapi import APIRouter

from app.api.v1 import auth, courts, bookings, payments

router = APIRouter()

router.include_router(auth.router, prefix="/auth", tags=["auth"])
router.include_router(courts.router, prefix="/courts", tags=["courts"])
router.include_router(bookings.router, prefix="/bookings", tags=["bookings"])
router.include_router(payments.router, prefix="/payments", tags=["payments"])
