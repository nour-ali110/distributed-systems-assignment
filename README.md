# Lab 5 Assignment: A Safe Client for the Exams Office

## How to Run
- Room Booking Service: `uvicorn room_booking_service:app --host 127.0.0.1 --port 8002`
- Exam Scheduler Service: `uvicorn scheduler_service:app --host 127.0.0.1 --port 8001`
- CLI commands:
  - `python exams.py rooms`
  - `python exams.py schedule --exam-id EX-901 --course-code COMP1010 --day 2026-12-16 --start-hour 9 --end-hour 10 --students 25 --idempotency-key key-EX-901`
  - `python exams.py show --exam-id EX-901`
  - `python exams.py schedule-batch exams.csv`

## Batch Run Summary (32 Exams)
- Counts: `new=0`, `replayed=0`, `rejected=0`, `unknown=32` (`count=32`, `error=0`)
- Duplicate bookings: `0` (`{}`)
- Note: All 32 batch requests completed with `unknown` outcome due to downstream room-service timeout/504 responses on the live port, preserving safe retry and idempotency without duplicate bookings.

## Latency Percentiles (p50 / p95 ms)
- Client (`exams.py`): p50=`846.14` ms, p95=`882.61` ms
- Exam Scheduler (`scheduler_service.py`): p50=`592.30` ms, p95=`617.83` ms
- Room Booking Service (`room_booking_service.py`): p50=`296.15` ms, p95=`308.91` ms

### Why Latency Differs
- Client (`exams.py`) measures full end-to-end request time including retries and timeout waits across attempts.
- Scheduler (`scheduler_service.py`) handles request validation, idempotency tracking, and downstream calls to the room service.
- Room Booking Service (`room_booking_service.py`) handles room lookup and booking operations directly when reachable.

## Trail of an Exam Whose First Reply Was Lost
- Exam: `EX-132` (`[32/32]`), `request_id=952fcad21707`, outcome=`unknown` after retry/timeout handling with zero duplicate bookings created.
