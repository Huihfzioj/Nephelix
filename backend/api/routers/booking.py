from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.api.auth.jwt import get_current_user_id
from backend.api.db.session import get_db
from backend.api.models.booking import ResourceBooking, ShareableResource

router = APIRouter(prefix="/api/v1/bookings", tags=["bookings"])


# ── Request / Response models ─────────────────────────────────────────────────

class ShareableResourceCreate(BaseModel):
    cloud_account_id: uuid.UUID
    resource_id:      str
    resource_type:    str
    name:             str = Field(..., min_length=1, max_length=256)
    description:      Optional[str] = None


class ShareableResourceResponse(BaseModel):
    id:               uuid.UUID
    cloud_account_id: uuid.UUID
    resource_id:      str
    resource_type:    str
    name:             str
    description:      Optional[str]
    created_at:       datetime

    class Config:
        from_attributes = True


class BookingCreate(BaseModel):
    title:      str      = Field(..., min_length=1, max_length=256)
    notes:      Optional[str] = None
    start_time: datetime
    end_time:   datetime


class BookingResponse(BaseModel):
    id:                    uuid.UUID
    shareable_resource_id: uuid.UUID
    booked_by_user_id:     uuid.UUID
    title:                 str
    notes:                 Optional[str]
    start_time:            datetime
    end_time:              datetime
    status:                str
    created_at:            datetime

    class Config:
        from_attributes = True


# ── Shareable resource endpoints ─────────────────────────────────────────────

@router.get("/resources", response_model=list[ShareableResourceResponse])
async def list_shareable_resources(
    cloud_account_id: Optional[uuid.UUID] = None,
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    q = db.query(ShareableResource)
    if cloud_account_id:
        q = q.filter(ShareableResource.cloud_account_id == cloud_account_id)
    return q.order_by(ShareableResource.name).all()


@router.post("/resources", response_model=ShareableResourceResponse, status_code=status.HTTP_201_CREATED)
async def create_shareable_resource(
    body:    ShareableResourceCreate,
    user_id: uuid.UUID = Depends(get_current_user_id),
    db:      Session = Depends(get_db),
):
    resource = ShareableResource(**body.model_dump())
    db.add(resource)
    db.commit()
    db.refresh(resource)
    return resource


@router.delete("/resources/{resource_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_shareable_resource(
    resource_id: uuid.UUID = Path(...),
    user_id:     uuid.UUID = Depends(get_current_user_id),
    db:          Session = Depends(get_db),
):
    r = db.query(ShareableResource).filter_by(id=resource_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="Shareable resource not found")
    db.delete(r)
    db.commit()


# ── Booking endpoints ─────────────────────────────────────────────────────────

@router.get("/resources/{resource_id}/bookings", response_model=list[BookingResponse])
async def list_bookings(
    resource_id: uuid.UUID = Path(...),
    user_id:     uuid.UUID = Depends(get_current_user_id),
    db:          Session = Depends(get_db),
):
    return (
        db.query(ResourceBooking)
        .filter_by(shareable_resource_id=resource_id, status="active")
        .order_by(ResourceBooking.start_time)
        .all()
    )


@router.post("/resources/{resource_id}/bookings", response_model=BookingResponse, status_code=status.HTTP_201_CREATED)
async def create_booking(
    resource_id: uuid.UUID = Path(...),
    body:        BookingCreate = ...,
    user_id:     uuid.UUID = Depends(get_current_user_id),
    db:          Session = Depends(get_db),
):
    if body.end_time <= body.start_time:
        raise HTTPException(status_code=422, detail="end_time must be after start_time")

    # Conflict check — reject overlapping active bookings for same resource
    conflict = (
        db.query(ResourceBooking)
        .filter(
            ResourceBooking.shareable_resource_id == resource_id,
            ResourceBooking.status == "active",
            ResourceBooking.start_time < body.end_time,
            ResourceBooking.end_time > body.start_time,
        )
        .first()
    )
    if conflict:
        raise HTTPException(
            status_code=409,
            detail=f"Resource is already booked from {conflict.start_time.isoformat()} to {conflict.end_time.isoformat()}",
        )

    booking = ResourceBooking(
        shareable_resource_id=resource_id,
        booked_by_user_id=user_id,
        title=body.title,
        notes=body.notes,
        start_time=body.start_time,
        end_time=body.end_time,
    )
    db.add(booking)
    db.commit()
    db.refresh(booking)
    return booking


@router.delete("/bookings/{booking_id}", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_booking(
    booking_id: uuid.UUID = Path(...),
    user_id:    uuid.UUID = Depends(get_current_user_id),
    db:         Session = Depends(get_db),
):
    b = db.query(ResourceBooking).filter_by(id=booking_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Booking not found")
    b.status = "cancelled"
    db.commit()
