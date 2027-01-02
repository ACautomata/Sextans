from __future__ import annotations

from datetime import datetime, timedelta


class ControlledClock:
    """A wall clock the test advances instead of sleeping through retry delays."""

    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now

    def timestamp(self) -> float:
        return self._now.timestamp()

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


class RecordingRuntimeGateway:
    """Records every run, resume and cancellation the dispatchers deliver."""

    def __init__(self) -> None:
        self.runs = []
        self.resumes = []
        self.cancellations = []
        self.started_teammates = []
        self.cancelled_teammates = []

    def start_run(self, request):
        self.runs.append(request)
        return request.run_id

    def resume(self, request, idempotency_key):
        self.resumes.append(request)
        return request.run_id

    def cancel(self, request):
        self.cancellations.append(request)
        return True

    def start_teammate(self, request):
        self.started_teammates.append(request)
        return request.run_id

    def cancel_teammate(self, request):
        self.cancelled_teammates.append(request)
        return True
