from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import subprocess
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote, urlparse
from uuid import uuid4

import psycopg
from minio import Minio
from minio.error import S3Error
from offline.healthcheck import DEFAULT_SERVICES, ComposeHealthCheck

from operations.capacity import CapacityThresholds


class BucketProbe(Protocol):
    def exists(self, bucket: str) -> bool: ...
    def writable(self, bucket: str) -> bool: ...
    def used_bytes(self, bucket: str) -> int: ...
    def reconcile(self, bucket: str, records: list[dict[str, object]]) -> dict[str, int]: ...


class MinioProbe:
    """A real bucket probe; the write check leaves no durable or auto-expiring object."""

    def __init__(self) -> None:
        self._client = Minio(
            os.environ.get("MINIO_ENDPOINT", "minio:9000"),
            access_key=os.environ.get("MINIO_ACCESS_KEY", "minioadmin"),
            secret_key=os.environ.get("MINIO_SECRET_KEY", "minioadmin"),
            secure=os.environ.get("MINIO_SECURE", "false").lower() == "true",
        )

    def exists(self, bucket: str) -> bool:
        return bool(self._client.bucket_exists(bucket))

    def writable(self, bucket: str) -> bool:
        key = f"operations/preflight/{uuid4()}.probe"
        payload = b"sextans-operations-write-check"
        try:
            self._client.put_object(bucket, key, io.BytesIO(payload), len(payload))
            response = self._client.get_object(bucket, key)
            try:
                if response.read() != payload:
                    return False
            finally:
                response.close()
                response.release_conn()
            return True
        finally:
            # Only the uniquely named probe is removed; no trajectory key is touched.
            with suppress(S3Error):
                self._client.remove_object(bucket, key)

    def used_bytes(self, bucket: str) -> int:
        return sum(
            item.size or 0
            for item in self._client.list_objects(bucket, recursive=True)
            if item.object_name.startswith("raw/")
        )

    def reconcile(self, bucket: str, records: list[dict[str, object]]) -> dict[str, int]:
        expected = {str(row["object_key"]): row for row in records if row["complete"]}
        staging = {str(row["staging_key"]) for row in records if not row["complete"]}
        actual = list(self._client.list_objects(bucket, recursive=True))
        actual_raw = {
            item.object_name: item for item in actual if item.object_name.startswith("raw/")
        }
        anomalies = {"missing": 0, "hash": 0, "length": 0, "orphan": 0, "stale_staging": 0}
        for key, row in expected.items():
            item = actual_raw.get(key)
            if item is None:
                anomalies["missing"] += 1
                continue
            if item.size != row["byte_length"]:
                anomalies["length"] += 1
            response = self._client.get_object(bucket, key)
            try:
                digest = hashlib.sha256(response.read()).hexdigest()
            finally:
                response.close()
                response.release_conn()
            if digest != row["sha256"]:
                anomalies["hash"] += 1
        anomalies["orphan"] = len(set(actual_raw) - set(expected))
        cutoff = datetime.now(UTC).timestamp() - float(
            os.environ.get("ARCHIVE_OLDEST_PENDING_SECONDS", "300")
        )
        anomalies["stale_staging"] = sum(
            item.object_name.startswith("raw-staging/")
            and item.object_name not in staging
            and item.last_modified is not None
            and item.last_modified.timestamp() < cutoff
            for item in actual
        )
        return anomalies


@dataclass(frozen=True)
class ProjectionState:
    pending_archive: int
    oldest_pending_seconds: float
    archive_anomalies: int
    inbox_backlog: int
    outbox_backlog: int
    projection_lag: int


class DatabaseProbe:
    def __init__(self, url: str) -> None:
        parsed = urlparse(url)
        self._conninfo = psycopg.conninfo.make_conninfo(
            host=parsed.hostname or "postgres",
            port=parsed.port or 5432,
            dbname=unquote(parsed.path.lstrip("/")),
            user=unquote(parsed.username or ""),
            password=unquote(parsed.password or ""),
        )

    def snapshot(self) -> ProjectionState:
        # Only counts/timestamps are read. Raw payloads, SQL memory summaries and
        # task/team descriptions never leave the database in operational diagnostics.
        with psycopg.connect(self._conninfo) as conn, conn.cursor() as cursor:
            cursor.execute("""
                SELECT count(*) FILTER (WHERE NOT complete),
                    COALESCE(EXTRACT(EPOCH FROM now()
                        - min(staged_at) FILTER (WHERE NOT complete)), 0),
                    count(*) FILTER (WHERE complete AND object_key IS NULL)
                FROM session.raw_archive_record
            """)
            pending, oldest, missing = cursor.fetchone()
            cursor.execute("SELECT count(*) FROM session.event_inbox WHERE status <> 'processed'")
            inbox = cursor.fetchone()[0]
            cursor.execute("""
                SELECT (SELECT count(*) FROM session.outbox_event WHERE published_at IS NULL)
                    + (SELECT count(*) FROM session.task_event_outbox WHERE published_at IS NULL)
            """)
            outbox = cursor.fetchone()[0]
            # `received` also represents a durable asynchronous wait. Only an event
            # which the dispatcher could select right now is projection lag.
            cursor.execute("""
                WITH pending AS (
                    SELECT inbox.task_id, event.event_type, event.payload
                    FROM session.event_inbox inbox
                    JOIN session.task_event event ON event.event_id = inbox.event_id
                    JOIN session.session task ON task.id = inbox.task_id
                    WHERE inbox.status = 'received'
                      AND task.run_state IN ('idle', 'waiting', 'interrupted', 'cancelled')
                      AND event.event_type IN (
                          'user.message.received', 'collaboration.message.received',
                          'run.cancel_requested', 'interrupt.rejected', 'interrupt.confirmed',
                          'mcp.operation.completed', 'mcp.operation.failed',
                          'teammate.completed', 'teammate.failed', 'teammate.cancelled',
                          'team.task.completed', 'team.task.failed', 'team.task.cancelled'
                      )
                )
                SELECT count(*) FROM pending event
                JOIN session.session task ON task.id = event.task_id
                WHERE task.run_state <> 'waiting'
                   OR event.event_type IN (
                       'user.message.received', 'collaboration.message.received',
                       'run.cancel_requested', 'interrupt.rejected', 'interrupt.confirmed'
                   )
                   OR EXISTS (
                       SELECT 1 FROM jsonb_array_elements(task.waiting_for) waiting
                       WHERE waiting->>'operation_id' = event.payload->>'operation_id'
                   )
            """)
            lag = cursor.fetchone()[0]
        return ProjectionState(pending, float(oldest), int(missing), inbox, outbox, lag)

    def archive_records(self) -> list[dict[str, object]]:
        with psycopg.connect(self._conninfo) as conn, conn.cursor() as cursor:
            cursor.execute("""
                SELECT object_key, staging_key, sha256, byte_length, complete
                FROM session.raw_archive_record
            """)
            return [
                dict(
                    zip(
                        ("object_key", "staging_key", "sha256", "byte_length", "complete"),
                        row,
                        strict=True,
                    )
                )
                for row in cursor.fetchall()
            ]


class OperationsPreflight:
    def __init__(self, objects: BucketProbe, database, thresholds: CapacityThresholds) -> None:
        self._objects = objects
        self._database = database
        self._thresholds = thresholds

    def evaluate(self) -> dict[str, object]:
        bucket = os.environ.get("MINIO_RAW_ARCHIVE_BUCKET", "runtime-archive")
        checks = {"archive_bucket_exists": self._objects.exists(bucket)}
        checks["archive_bucket_writable"] = checks[
            "archive_bucket_exists"
        ] and self._objects.writable(bucket)
        state = self._database.snapshot()
        reconciliation = (
            self._objects.reconcile(bucket, self._database.archive_records())
            if checks["archive_bucket_exists"]
            else {"missing": 1}
        )
        anomaly_count = sum(reconciliation.values())
        capacity = (
            self._thresholds.evaluate(self._objects.used_bytes(bucket))
            if checks["archive_bucket_exists"]
            else {
                "status": "fail_closed",
                "archive_writes_allowed": False,
                "automatic_deletion": False,
            }
        )
        checks.update(
            {
                "archive_completion": state.oldest_pending_seconds
                <= float(os.environ.get("ARCHIVE_OLDEST_PENDING_SECONDS", "300")),
                "archive_reconciliation": state.archive_anomalies == 0 and anomaly_count == 0,
                "inbox_backlog": state.inbox_backlog
                <= int(os.environ.get("INBOX_BACKLOG_MAX", "100")),
                "outbox_backlog": state.outbox_backlog
                <= int(os.environ.get("OUTBOX_BACKLOG_MAX", "100")),
                "projection_lag": state.projection_lag
                <= int(os.environ.get("PROJECTION_LAG_MAX", "10")),
                "capacity": capacity["archive_writes_allowed"],
            }
        )
        return {
            "status": "ok" if all(checks.values()) else "degraded",
            "checks": checks,
            "capacity": capacity,
            "counts": {
                "archive_pending": state.pending_archive,
                "archive_oldest_pending_seconds": state.oldest_pending_seconds,
                "archive_anomalies": state.archive_anomalies + anomaly_count,
                "inbox_backlog": state.inbox_backlog,
                "outbox_backlog": state.outbox_backlog,
                "projection_lag": state.projection_lag,
            },
            "reconciliation": reconciliation,
            "consistency": "object keys/hashes and counts only; no memory or team content",
        }


class PreflightMetricsRenderer:
    """Metadata-only Prometheus exposition from the same authoritative preflight."""

    def render(self, report: dict[str, object]) -> str:
        checks = report.get("checks", {})
        counts = report.get("counts", {})
        capacity = report.get("capacity", {})
        status = {"ok": 0, "warning": 1, "fail_closed": 2}.get(str(capacity.get("status")), 2)
        values = {
            "sextans_archive_preflight_ok": 1 if all(checks.values()) else 0,
            "sextans_archive_pending_records": counts.get("archive_pending", 1),
            "sextans_archive_oldest_pending_seconds": counts.get(
                "archive_oldest_pending_seconds", 0
            ),
            "sextans_archive_reconciliation_anomalies": counts.get("archive_anomalies", 1),
            "sextans_inbox_backlog": counts.get("inbox_backlog", 0),
            "sextans_outbox_backlog_total": counts.get("outbox_backlog", 0),
            "sextans_projection_lag": counts.get("projection_lag", 0),
            "sextans_archive_capacity_status": status,
            "sextans_archive_capacity_used_bytes": capacity.get("used_bytes", 0),
            "sextans_archive_capacity_warning_bytes": capacity.get("warning_bytes", 0),
            "sextans_archive_capacity_fail_closed_bytes": capacity.get("fail_closed_bytes", 0),
        }
        lines = []
        for name, value in values.items():
            lines.extend((f"# TYPE {name} gauge", f"{name} {float(value)}"))
        return "\n".join(lines) + "\n"


OperationsMetrics = PreflightMetricsRenderer()


class PreflightMetricsHandler(BaseHTTPRequestHandler):
    """Serves exported preflight metrics and health checks over HTTP."""

    def __init__(self, exporter: OperationsExporter, *args, **kwargs) -> None:
        self._exporter = exporter
        super().__init__(*args, **kwargs)

    def do_GET(self) -> None:
        if self.path not in {"/metrics", "/healthz"}:
            self.send_error(404)
            return
        data = self._exporter.render().encode() if self.path == "/metrics" else b"ok\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: object) -> None:
        return


class OperationsExporter:
    """Continuously expose preflight counters, never raw task or memory content."""

    def __init__(self, preflight: OperationsPreflight) -> None:
        self._preflight = preflight
        self._metrics = "# preflight has not run\n"
        self._lock = threading.Lock()

    def sample(self) -> None:
        try:
            text = OperationsMetrics.render(self._preflight.evaluate())
        except Exception:
            text = "# TYPE sextans_archive_preflight_ok gauge\nsextans_archive_preflight_ok 0\n"
        with self._lock:
            self._metrics = text

    def render(self) -> str:
        with self._lock:
            return self._metrics

    def serve(self, port: int, interval: float) -> None:
        def sampling() -> None:
            while True:
                self.sample()
                time.sleep(interval)

        self.sample()
        threading.Thread(target=sampling, daemon=True).start()
        ThreadingHTTPServer(
            ("0.0.0.0", port), partial(PreflightMetricsHandler, self)
        ).serve_forever()


class PreflightCommand:
    def run(self, argv: list[str] | None = None) -> int:
        parser = argparse.ArgumentParser(
            description="Fail closed on missing archive services or capacity"
        )
        parser.add_argument("--report", default="")
        parser.add_argument("--compose-file", default="")
        parser.add_argument("--metrics", default="")
        parser.add_argument("--serve", action="store_true")
        parser.add_argument("--listen-port", type=int, default=8013)
        parser.add_argument("--sample-interval", type=float, default=15)
        args = parser.parse_args(argv)
        if args.serve:
            OperationsExporter(
                OperationsPreflight(
                    MinioProbe(),
                    DatabaseProbe(os.environ["DATABASE_URL"]),
                    CapacityThresholds.from_values(
                        int(os.environ.get("ARCHIVE_WARNING_BYTES", "1073741824")),
                        int(os.environ.get("ARCHIVE_FAIL_CLOSED_BYTES", "2147483648")),
                        int(os.environ.get("ARCHIVE_EXPECTED_TOTAL_BYTES", "0")),
                    ),
                )
            ).serve(args.listen_port, args.sample_interval)
            return 0
        if args.compose_file:
            output = subprocess.run(
                [
                    "docker",
                    "compose",
                    "-p",
                    os.environ.get("COMPOSE_PROJECT_NAME", "sextans"),
                    "-f",
                    args.compose_file,
                    "ps",
                    "--format",
                    "json",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            if output.returncode != 0:
                print("compose services unavailable; preflight failed")
                return 1
            healthy, problems = ComposeHealthCheck(DEFAULT_SERVICES).evaluate(output.stdout)
            if not healthy:
                print(json.dumps({"status": "degraded", "missing_services": problems}))
                return 1
        try:
            thresholds = CapacityThresholds.from_values(
                int(os.environ.get("ARCHIVE_WARNING_BYTES", "1073741824")),
                int(os.environ.get("ARCHIVE_FAIL_CLOSED_BYTES", "2147483648")),
                int(os.environ.get("ARCHIVE_EXPECTED_TOTAL_BYTES", "0")),
            )
            report = OperationsPreflight(
                MinioProbe(), DatabaseProbe(os.environ["DATABASE_URL"]), thresholds
            ).evaluate()
        except Exception as exc:
            report = {
                "status": "degraded",
                "checks": {"preflight": False},
                "reason": type(exc).__name__,
            }
        if args.report:
            Path(args.report).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        if args.metrics:
            Path(args.metrics).parent.mkdir(parents=True, exist_ok=True)
            Path(args.metrics).write_text(OperationsMetrics.render(report), encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False))
        return 0 if report["status"] == "ok" else 1


def main(argv: list[str] | None = None) -> int:
    return PreflightCommand().run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
