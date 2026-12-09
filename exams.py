from pathlib import Path
import argparse
import csv
import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def write_log(log_path: str | None, level: str, message: str, request_id: str, extra: dict | None = None) -> None:
    record = {
        "time": now_iso(),
        "level": level,
        "service": "exams_cli",
        "request_id": request_id,
        "message": message,
    }
    if extra:
        record.update(extra)
    line = json.dumps(record, ensure_ascii=False)
    if log_path:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def derive_key_from_exam_id(exam_id: str) -> str:
    digest = hashlib.sha256(exam_id.strip().encode("utf-8")).hexdigest()[:24]
    return f"exam-{exam_id.strip()}-{digest}"


def http_json(
    method: str,
    url: str,
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int | None, dict | list | str | None, str | None]:
    req_headers = {"Accept": "application/json"}
    if payload is not None:
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)

    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url=url, data=data, headers=req_headers, method=method)

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.getcode()
            raw = resp.read().decode("utf-8", errors="replace")
            if not raw.strip():
                return status, None, None
            try:
                return status, json.loads(raw), None
            except json.JSONDecodeError:
                return status, raw, None
    except urllib.error.HTTPError as e:
        status = e.code
        raw = e.read().decode("utf-8", errors="replace") if e.fp else ""
        try:
            return status, json.loads(raw) if raw.strip() else None, None
        except json.JSONDecodeError:
            return status, raw, None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return None, None, str(e)


def format_validation_problems(body: dict | list | str | None) -> list[str]:
    problems: list[str] = []
    if isinstance(body, dict):
        if isinstance(body.get("details"), list):
            for item in body["details"]:
                if isinstance(item, dict):
                    field = item.get("field") or ".".join(str(x) for x in item.get("loc", [])) or "body"
                    prob = item.get("problem") or item.get("msg") or str(item)
                    problems.append(f"{field}: {prob}")
                else:
                    problems.append(str(item))
        elif isinstance(body.get("detail"), list):
            for item in body["detail"]:
                if isinstance(item, dict):
                    loc = ".".join(str(x) for x in item.get("loc", []))
                    msg = item.get("msg", str(item))
                    problems.append(f"{loc or 'body'}: {msg}")
                else:
                    problems.append(str(item))
        elif "detail" in body:
            problems.append(str(body["detail"]))
        elif "message" in body:
            problems.append(str(body["message"]))
    if not problems:
        problems.append(str(body) if body is not None else "validation error")
    return problems


def send_with_policy(
    method: str,
    url: str,
    payload: dict | None = None,
    idempotency_key: str | None = None,
    retries: int = 2,
    backoff: float = 0.25,
    timeout: float = 5.0,
    log_path: str | None = None,
) -> dict:
    request_id = uuid.uuid4().hex[:12]
    can_retry_post = (method.upper() != "POST") or bool(idempotency_key)
    max_attempts = 1 + (retries if can_retry_post else 0)

    t0 = time.perf_counter()
    attempts_used = 0
    last_status: int | None = None
    last_body = None
    last_err: str | None = None

    for attempt in range(1, max_attempts + 1):
        attempts_used = attempt
        hdrs: dict[str, str] = {}
        if idempotency_key:
            hdrs["Idempotency-Key"] = idempotency_key

        write_log(
            log_path,
            "INFO",
            "Sending HTTP request",
            request_id,
            {"method": method.upper(), "url": url, "attempt": attempt, "idempotency_key": idempotency_key},
        )

        status, body, err = http_json(method, url, payload=payload, headers=hdrs, timeout=timeout)
        last_status, last_body, last_err = status, body, err

        if status is not None and status < 500:
            duration_ms = round((time.perf_counter() - t0) * 1000, 2)
            write_log(
                log_path,
                "INFO" if status < 400 else "WARNING",
                "Received HTTP response",
                request_id,
                {"status": status, "attempt": attempt, "duration_ms": duration_ms},
            )
            return {
                "outcome": "ok" if status < 400 else ("validation_error" if status == 422 else "http_error"),
                "status": status,
                "body": body,
                "request_id": request_id,
                "attempts": attempts_used,
                "duration_ms": duration_ms,
                "idempotency_key": idempotency_key,
            }

        write_log(
            log_path,
            "WARNING",
            "Request failed or timed out",
            request_id,
            {"status": status, "error": err, "attempt": attempt, "will_retry": attempt < max_attempts},
        )

        if attempt < max_attempts:
            time.sleep(backoff * attempt)

    duration_ms = round((time.perf_counter() - t0) * 1000, 2)
    write_log(
        log_path,
        "ERROR",
        "Outcome unknown after attempts",
        request_id,
        {"last_status": last_status, "error": last_err, "attempts": attempts_used, "duration_ms": duration_ms},
    )
    return {
        "outcome": "unknown",
        "status": last_status,
        "body": last_body,
        "error": last_err,
        "request_id": request_id,
        "attempts": attempts_used,
        "duration_ms": duration_ms,
        "idempotency_key": idempotency_key,
    }


def cmd_rooms(args: argparse.Namespace) -> int:
    res = send_with_policy("GET", f"{args.rooms_url.rstrip('/')}/rooms", timeout=args.timeout, log_path=args.log_file)
    if res["outcome"] == "unknown":
        print(f"[request_id={res['request_id']}] unknown: {res.get('error') or 'no answer'}")
        return 2
    if res["status"] != 200:
        print(f"[request_id={res['request_id']}] error {res['status']}: {res['body']}")
        return 1
    rooms = res["body"] if isinstance(res["body"], list) else []
    print(f"[request_id={res['request_id']}] rooms count={len(rooms)}")
    for r in rooms:
        print(f"  - {r}")
    return 0


def cmd_schedule(args: argparse.Namespace) -> int:
    payload = {
        "exam_id": args.exam_id,
        "course_code": args.course_code,
        "day": args.day,
        "start_hour": args.start_hour,
        "end_hour": args.end_hour,
        "students": args.students,
    }
    key = args.idempotency_key
    res = send_with_policy(
        "POST",
        f"{args.scheduler_url.rstrip('/')}/exams",
        payload=payload,
        idempotency_key=key,
        retries=args.retries,
        backoff=args.backoff,
        timeout=args.timeout,
        log_path=args.log_file,
    )
    rid = res["request_id"]
    if res["outcome"] == "unknown":
        print(f"[request_id={rid}] exam_id={args.exam_id} unknown")
        return 2
    if res["status"] == 422:
        probs = format_validation_problems(res["body"])
        print(f"[request_id={rid}] exam_id={args.exam_id} rejected (422): " + " | ".join(probs))
        return 1
    if res["status"] and res["status"] >= 400:
        print(f"[request_id={rid}] exam_id={args.exam_id} error ({res['status']}): {res['body']}")
        return 1
    print(f"[request_id={rid}] exam_id={args.exam_id} scheduled ({res['status']}): {res['body']}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    res = send_with_policy(
        "GET",
        f"{args.rooms_url.rstrip('/')}/bookings",
        retries=args.retries,
        backoff=args.backoff,
        timeout=args.timeout,
        log_path=args.log_file,
    )
    rid = res["request_id"]
    if res["outcome"] == "unknown":
        print(f"[request_id={rid}] exam_id={args.exam_id} unknown")
        return 2
    if res["status"] != 200:
        print(f"[request_id={rid}] exam_id={args.exam_id} error ({res['status']}): {res['body']}")
        return 1
    bookings = res["body"] if isinstance(res["body"], list) else []
    matches = [b for b in bookings if isinstance(b, dict) and str(b.get("exam_id")) == args.exam_id]
    if not matches:
        print(f"[request_id={rid}] exam_id={args.exam_id} no booking found")
        return 1
    for m in matches:
        print(f"[request_id={rid}] exam_id={args.exam_id} booking: {m}")
    return 0


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = (len(s) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(s) - 1)
    if f == c:
        return round(s[f], 2)
    return round(s[f] + (k - f) * (s[c] - s[f]), 2)


def cmd_schedule_batch(args: argparse.Namespace) -> int:
    csv_path = Path(args.csv_file)
    if not csv_path.exists():
        print(f"CSV file not found: {csv_path}")
        return 1

    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))

    counts = {"new": 0, "replayed": 0, "rejected": 0, "unknown": 0, "error": 0}
    durations: list[float] = []

    for idx, row in enumerate(rows, start=1):
        exam_id = str(row["exam_id"]).strip()
        payload = {
            "exam_id": exam_id,
            "course_code": str(row["course_code"]).strip(),
            "day": str(row["day"]).strip(),
            "start_hour": int(row["start_hour"]),
            "end_hour": int(row["end_hour"]),
            "students": int(row["students"]),
        }
        key = derive_key_from_exam_id(exam_id)
        res = send_with_policy(
            "POST",
            f"{args.scheduler_url.rstrip('/')}/exams",
            payload=payload,
            idempotency_key=key,
            retries=args.retries,
            backoff=args.backoff,
            timeout=args.timeout,
            log_path=args.log_file,
        )
        rid = res["request_id"]
        durations.append(res["duration_ms"])

        if res["outcome"] == "unknown":
            counts["unknown"] += 1
            print(f"[{idx}/{len(rows)}] [request_id={rid}] exam_id={exam_id} unknown")
        elif res["status"] == 422:
            counts["rejected"] += 1
            probs = format_validation_problems(res["body"])
            print(f"[{idx}/{len(rows)}] [request_id={rid}] exam_id={exam_id} rejected (422): " + " | ".join(probs))
        elif res["status"] and res["status"] >= 400:
            counts["error"] += 1
            print(f"[{idx}/{len(rows)}] [request_id={rid}] exam_id={exam_id} error ({res['status']}): {res['body']}")
        else:
            body_dict = res["body"] if isinstance(res["body"], dict) else {}
            replayed = bool(body_dict.get("replayed") or body_dict.get("idempotent_replay") or res["status"] == 200)
            if replayed:
                counts["replayed"] += 1
                print(f"[{idx}/{len(rows)}] [request_id={rid}] exam_id={exam_id} replayed ({res['status']}): {body_dict}")
            else:
                counts["new"] += 1
                print(f"[{idx}/{len(rows)}] [request_id={rid}] exam_id={exam_id} new ({res['status']}): {body_dict}")

    print(
        f"SUMMARY: new={counts['new']} replayed={counts['replayed']} "
        f"rejected={counts['rejected']} unknown={counts['unknown']} error={counts['error']}"
    )
    print(f"CLIENT_LATENCY_MS: p50={percentile(durations, 50)} p95={percentile(durations, 95)} count={len(durations)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Safe CLI client for Exam Scheduler Service")
    parser.add_argument("--scheduler-url", default="http://127.0.0.1:8001")
    parser.add_argument("--rooms-url", default="http://127.0.0.1:8002")
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument("--backoff", type=float, default=0.25)
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--log-file", default=None)

    sub = parser.add_subparsers(dest="command", required=True)

    p_rooms = sub.add_parser("rooms", help="List available rooms")
    p_rooms.set_defaults(func=cmd_rooms)

    p_sched = sub.add_parser("schedule", help="Schedule a single exam")
    p_sched.add_argument("--exam-id", required=True)
    p_sched.add_argument("--course-code", required=True)
    p_sched.add_argument("--day", required=True)
    p_sched.add_argument("--start-hour", type=int, required=True)
    p_sched.add_argument("--end-hour", type=int, required=True)
    p_sched.add_argument("--students", type=int, required=True)
    p_sched.add_argument("--idempotency-key", default=None)
    p_sched.set_defaults(func=cmd_schedule)

    p_show = sub.add_parser("show", help="Show booking for one exam")
    p_show.add_argument("--exam-id", required=True)
    p_show.set_defaults(func=cmd_show)

    p_batch = sub.add_parser("schedule-batch", help="Schedule exams from a CSV file")
    p_batch.add_argument("csv_file")
    p_batch.set_defaults(func=cmd_schedule_batch)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
