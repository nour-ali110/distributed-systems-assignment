import asyncio
import os
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

import asyncio
import os
import random
from datetime import date, datetime
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field, model_validator
from observability import setup

ROOM_DELAY = float(os.getenv("ROOM_DELAY", "0"))
ROOM_FAIL_RATE = float(os.getenv("ROOM_FAIL_RATE", "0"))

app = FastAPI(title="Room Booking Service")


@app.middleware("http")
async def slow_down_or_fail(request: Request, call_next):
    if ROOM_DELAY > 0:
        await asyncio.sleep(ROOM_DELAY)
    if ROOM_FAIL_RATE > 0 and random.random() < ROOM_FAIL_RATE:
        raise RuntimeError("simulated failure in Room Booking Service")
    return await call_next(request)


log = setup(app, "room_booking")


def validate_not_past_day(day_str: str) -> str:
    try:
        parsed_day = datetime.strptime(day_str.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError("day must be a valid date in YYYY-MM-DD format") from exc
    if parsed_day < date.today():
        raise ValueError("day must not be in the past")
    return parsed_day.isoformat()


class RoomCreate(BaseModel):
    room_id: str = Field(pattern=r"^[A-Z0-9_-]{2,20}$")
    capacity: int = Field(ge=1, le=500)


class AssignBookingRequest(BaseModel):
    exam_id: str = Field(pattern=r"^EX-\d{3,6}$")
    course_code: str = Field(pattern=r"^[A-Z]{4}\d{4}$")
    day: str = Field(min_length=1)
    start_hour: int = Field(ge=0, le=23)
    end_hour: int = Field(ge=1, le=24)
    students: int = Field(ge=1, le=500)

    @model_validator(mode="after")
    def validate_booking_rules(self):
        errors: list[dict] = []

        try:
            self.day = validate_not_past_day(self.day)
        except ValueError as exc:
            errors.append({
                "loc": ["body", "day"],
                "msg": str(exc),
                "type": "value_error",
            })

        if self.end_hour <= self.start_hour:
            errors.append({
                "loc": ["body", "end_hour"],
                "msg": "end_hour must be greater than start_hour",
                "type": "value_error",
            })

        if errors:
            from fastapi.exceptions import RequestValidationError
            raise RequestValidationError(errors)

        return self


rooms: dict[str, dict] = {}
bookings: dict[str, dict] = {}


def is_free(room_id: str, day: str, start_hour: int, end_hour: int) -> bool:
    for b in bookings.values():
        if b["room_id"] == room_id and b["day"] == day:
            if not (end_hour <= b["start_hour"] or start_hour >= b["end_hour"]):
                return False
    return True


@app.post("/rooms", status_code=201)
def create_room(room: RoomCreate):
    if room.room_id in rooms:
        log.info("room already exists", extra={"fields": {"room_id": room.room_id}})
        raise HTTPException(409, "Room already exists")
    data = room.model_dump()
    rooms[room.room_id] = data
    log.info("room created", extra={"fields": {"room_id": room.room_id, "capacity": room.capacity}})
    return data


@app.get("/rooms")
def list_rooms():
    return list(rooms.values())


@app.post("/bookings/assign", status_code=201)
def assign_booking(req: AssignBookingRequest):
    if req.exam_id in bookings:
        log.info("booking already exists", extra={"fields": {"exam_id": req.exam_id}})
        return bookings[req.exam_id]

    suitable = [
        r for r in rooms.values()
        if r["capacity"] >= req.students and is_free(r["room_id"], req.day, req.start_hour, req.end_hour)
    ]
    if not suitable:
        log.info(
            "no free room available",
            extra={"fields": {"exam_id": req.exam_id, "day": req.day, "students": req.students}},
        )
        raise HTTPException(409, "No free room large enough")

    suitable.sort(key=lambda r: r["capacity"])
    chosen = suitable[0]
    record = {
        "exam_id": req.exam_id,
        "course_code": req.course_code,
        "day": req.day,
        "start_hour": req.start_hour,
        "end_hour": req.end_hour,
        "students": req.students,
        "room_id": chosen["room_id"],
        "capacity": chosen["capacity"],
    }
    bookings[req.exam_id] = record
    log.info(
        "room assigned",
        extra={
            "fields": {
                "exam_id": req.exam_id,
                "room_id": chosen["room_id"],
                "day": req.day,
            }
        },
    )
    return record


@app.get("/bookings")
def list_bookings():
    return list(bookings.values())