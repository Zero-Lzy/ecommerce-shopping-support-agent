"""Local HTTP and SSE entry point for background retail tasks."""

import argparse
from datetime import date, datetime, time, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from urllib.parse import urlsplit

from background_jobs import JobQueue
from order_store import DEMO_OWNER, OrderError, encode


class JobHTTPServer(ThreadingHTTPServer):
    def __init__(self, queue, port=0):
        super().__init__(("127.0.0.1", port), JobHandler)
        self.queue = queue


class JobHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, *_args):
        pass

    def json_response(self, code, value, *, retry=False):
        body = encode(value).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if retry:
            self.send_header("Retry-After", "1")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.route()

    def do_POST(self):
        self.route()

    def read_job(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 1 <= size <= 16_384:
                raise ValueError
            return json.loads(self.rfile.read(size).decode("utf-8"))
        except ValueError as exc:
            raise OrderError("INVALID_JOB", "需要不超过 16 KiB 的 UTF-8 JSON 请求。") from exc

    def route(self):
        parts = urlsplit(self.path).path.strip("/").split("/")
        owner = (self.headers.get("X-Tenant", DEMO_OWNER["tenant"]),
                 self.headers.get("X-Actor", DEMO_OWNER["actor"]))
        queue = self.server.queue
        try:
            if parts == ["jobs"] and self.command == "POST":
                job, replayed = queue.submit(self.read_job(), owner)
                self.json_response(200 if replayed else 202, {**job, "replayed": replayed})
            elif len(parts) == 2 and parts[0] == "jobs" and self.command == "GET":
                self.json_response(200, queue.status(parts[1], owner))
            elif len(parts) == 3 and parts[0] == "jobs" and parts[2] == "cancel" and self.command == "POST":
                self.json_response(200, queue.cancel(parts[1], owner))
            elif len(parts) == 3 and parts[0] == "jobs" and parts[2] == "events" and self.command == "GET":
                self.send_events(parts[1], owner)
            elif len(parts) == 3 and parts[0] == "jobs" and parts[2] == "trace" and self.command == "GET":
                self.json_response(200, queue.replay(parts[1], owner))
            elif len(parts) == 3 and parts[0] == "jobs" and parts[2] == "rerun" and self.command == "POST":
                self.json_response(202, queue.rerun(parts[1], owner))
            else:
                self.json_response(404, {"error": "ROUTE_NOT_FOUND"})
        except OrderError as exc:
            status = {"QUEUE_FULL": 429, "JOB_NOT_FOUND": 404, "FORBIDDEN": 403,
                      "IDEMPOTENCY_CONFLICT": 409, "WRITE_RERUN_BLOCKED": 409, "JOB_NOT_FINISHED": 409}.get(exc.code, 400)
            self.json_response(status, {"error": exc.code, "message": str(exc)}, retry=status == 429)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            # Transport disconnects never cancel the underlying job.
            pass

    def send_events(self, job_id, owner):
        header = self.headers.get("Last-Event-ID", "0")
        if not header.isascii() or not header.isdecimal() or len(header) > 18:
            raise OrderError("INVALID_CURSOR", "Last-Event-ID 需要任务内的非负整数序号。")
        after = int(header)
        events, done = self.server.queue.events_after(job_id, owner, after)
        if not events and done:
            self.send_response(204)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        while True:
            for event in events:
                after = event["seq"]
                msg = f"id: {after}\nevent: {event['event']}\ndata: {encode(event)}\n\n"
                self.wfile.write(msg.encode("utf-8"))
                self.wfile.flush()
            if done:
                return
            events, done = self.server.queue.events_after(job_id, owner, after, wait_seconds=5)
            if not events and not done:
                self.wfile.write(b": waiting\n\n")
                self.wfile.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orders-db", required=True)
    parser.add_argument("--queue-db", required=True)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--tenant-limit", type=int, default=1)
    parser.add_argument("--pending-limit", type=int, default=10)
    parser.add_argument("--report-limit", type=int, default=1)
    parser.add_argument("--demo-date", type=date.fromisoformat)
    args = parser.parse_args()
    clock = None
    if args.demo_date:
        def clock():
            return datetime.combine(args.demo_date, time.min, timezone.utc)
    try:
        queue = JobQueue(args.orders_db, args.queue_db, workers=args.workers, tenant_limit=args.tenant_limit,
                         pending_limit=args.pending_limit, report_limit=args.report_limit, clock=clock)
        with queue.open(), JobHTTPServer(queue, args.port) as server:
            print(f"http://127.0.0.1:{server.server_port}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except (OrderError, OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
