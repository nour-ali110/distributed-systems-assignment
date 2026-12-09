import asyncio
import os
from datetime import date, datetime
import httpx
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, model_validator
from observability import request_id, setup

ROOM_SERVICE_URL = os.getenv("ROOM_SERVICE_URL", "http://127.0.0.1:8001")
REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "2.0"))
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "3"))

app = FastAPI(title="Exam Scheduler Service")
log = setup(app, "exam_scheduler")


def validate_not_past_day(day_str: str) -> str:
    try:
        parsed_day = datetime.strptime(day_str.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError("day must be a valid date in YYYY-MM-DD format") from exc
    if parsed_day < date.today():
        raise ValueError("day must not be in the past")
    return parsed_day.isoformat()


class ExamRequest(BaseModel):
    exam_id: str = Field(pattern=r"^EX-\d{3,6}$")
    course_code: str = Field(pattern=r"^[A-Z]{4}\d{4}$")
    day: str = Field(min_length=1)
    start_hour: int = Field(ge=0, le=23)
    end_hour: int = Field(ge=1, le=24)
    students: int = Field(ge=1, le=500)

    @model_validator(mode="after")
    def validate_exam_rules(self):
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
            raise RequestValidationError(errors)

        return self


def is_free(bookings: list[dict], room_id: str, day: str, start_hour: int, end_hour: int) -> bool:
    for b in bookings:
        if b.get("room_id") == room_id and b.get("day") == day:
            if not (end_hour <= b["start_hour"] or start_hour >= b["end_hour"]):
                return False
    return True


async def call_with_retry(method: str, path: str, json_data: dict | None = None) -> httpx.Response:
    backoffs = [0.2, 0.5, 1.0]
    rid = request_id()
    headers = {"X-Request-ID": rid} if rid and rid != "-" else {}
    last_reason = "Room Booking Service failed after retries"
    last_status: int | None = None
    saw_timeout = False
    saw_connect_error = False

    async with httpx.AsyncClient(base_url=ROOM_SERVICE_URL, timeout=REQUEST_TIMEOUT) as client:
        for attempt in range(1, MAX_RETRIES + 2):
            try:
                resp = await client.request(method, path, json=json_data, headers=headers)
                if resp.status_code < 500:
                    return resp

                last_status = resp.status_code
                last_reason = f"upstream_status_{resp.status_code}"
                log.warning(
                    "retrying room booking call",
                    extra={
                        "fields": {
                            "method": method,
                            "path": path,
                            "attempt": attempt,
                            "reason": last_reason,
                            "status": resp.status_code,
                        }
                    },
                )
            except httpx.TimeoutException as exc:
                saw_timeout = True
                last_reason = f"timeout: {str(exc) or 'request timed out'}"
                log.warning(
                    "retrying room booking call",
                    extra={
                        "fields": {
                            "method": method,
                            "path": path,
                            "attempt": attempt,
                            "reason": last_reason,
                        }
                    },
                )
            except (httpx.ConnectError, httpx.RequestError) as exc:
                saw_connect_error = True
                last_reason = f"connection_error: {str(exc) or 'unable to reach service'}"
                log.warning(
                    "retrying room booking call",
                    extra={
                        "fields": {
                            "method": method,
                            "path": path,
                            "attempt": attempt,
                            "reason": last_reason,
                        }
                    },
                )

            if attempt <= MAX_RETRIES:
                delay = backoffs[attempt - 1] if attempt - 1 < len(backoffs) else backoffs[-1]
                await asyncio.sleep(delay)

    if saw_timeout and not saw_connect_error and last_status is None:
        raise HTTPException(status_code=504, detail=f"Room Booking Service timeout: {last_reason}")
    if saw_connect_error and last_status is None:
        raise HTTPException(status_code=503, detail=f"Room Booking Service unreachable: {last_reason}")
    raise HTTPException(status_code=502, detail=f"Room Booking Service error after retries: {last_reason}")


@app.get("/config")
def get_config():
    return {
        "room_service_url": ROOM_SERVICE_URL,
        "timeout_seconds": REQUEST_TIMEOUT,
        "max_retries": MAX_RETRIES,
    }


@app.post("/exams", status_code=201)
async def schedule_exam(
    req: ExamRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    x_lose_first_reply: str | None = Header(default=None, alias="X-Lose-First-Reply"),
):
    lose_first = os.getenv("LOSE_FIRST_REPLY", "0").strip().lower() in {"1", "true", "yes", "on"} or ((x_lose_first_reply or "").strip().lower() in {"1", "true", "yes", "on"})
    store = globals().setdefault('_IDEMPOTENCY_STORE', {})
    lost_once = globals().setdefault('_LOST_ONCE_KEYS', set())
    req_body = req.model_dump(mode="json")
    if idempotency_key and idempotency_key in store:
        cached = store[idempotency_key]
        if cached.get("body") != req_body:
            raise HTTPException(
                status_code=422,
                detail="Idempotency-Key reused with a different request body",
            )
        response.status_code = cached["status_code"]
        return cached["payload"]
    rooms_resp = await call_with_retry("GET", "/rooms")
    if rooms_resp.status_code >= 400:
        raise HTTPException(status_code=502, detail="Failed to fetch rooms")
    rooms = rooms_resp.json()

    bookings_resp = await call_with_retry("GET", "/bookings")
    if bookings_resp.status_code >= 400:
        raise HTTPException(status_code=502, detail="Failed to fetch bookings")
    bookings = bookings_resp.json()

    suitable = [
        r for r in rooms
        if r.get("capacity", 0) >= req.students
           and is_free(bookings, r["room_id"], req.day, req.start_hour, req.end_hour)
    ]
    if not suitable:
        log.info(
            "no suitable room found",
            extra={"fields": {"exam_id": req.exam_id, "day": req.day, "students": req.students}},
        )
        raise HTTPException(status_code=409, detail="No free room large enough")

    suitable.sort(key=lambda r: r["capacity"])
    chosen = suitable[0]

    payload = {
        "exam_id": req.exam_id,
        "course_code": req.course_code,
        "day": req.day,
        "start_hour": req.start_hour,
        "end_hour": req.end_hour,
        "students": req.students,
    }
    book_resp = await call_with_retry("POST", "/bookings/assign", json_data=payload)
    if book_resp.status_code == 409:
        raise HTTPException(status_code=409, detail="Room became unavailable or conflict")
    if book_resp.status_code == 422:
        raise HTTPException(status_code=422, detail="Invalid booking payload")
    if book_resp.status_code >= 400:
        raise HTTPException(status_code=502, detail="Failed to confirm booking after retries")

    booking = book_resp.json()
    log.info(
        "exam scheduled",
        extra={
            "fields": {
                "exam_id": req.exam_id,
                "room_id": booking.get("room_id", chosen["room_id"]),
                "day": req.day,
            }
        },
    )
    payload = {
        "exam_id": req.exam_id,
        "course_code": req.course_code,
        "day": req.day,
        "start_hour": req.start_hour,
        "end_hour": req.end_hour,
        "students": req.students,
        "booking": booking,
    }
    if idempotency_key:
        store[idempotency_key] = {"status_code": 201, "payload": payload, "body": req_body}
        if lose_first and idempotency_key not in lost_once:
            lost_once.add(idempotency_key)
            raise HTTPException(status_code=503, detail="Simulated lost first reply")
    return payload
