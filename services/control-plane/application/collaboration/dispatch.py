from __future__ import annotations


class DispatchTeammateRuns:
    """Publishes persisted teammate work without holding the main assistant run."""

    def __init__(self, teammates, runtime) -> None:
        self._teammates = teammates
        self._runtime = runtime

    def execute(self) -> int:
        expire = getattr(self._teammates, "expire", None)
        if expire is not None:
            expire()
        started = 0
        for outbox in self._teammates.pending():
            if outbox.event_type == "teammate.cancel.requested":
                cancellation = self._teammates.cancellation_for(outbox)
                if cancellation is None:
                    continue
                try:
                    self._runtime.cancel_teammate(cancellation)
                except Exception:
                    continue
                self._teammates.published(outbox.id)
                continue
            request = self._teammates.request_for(outbox)
            if request is None:
                continue
            try:
                self._runtime.start_teammate(request)
            except Exception:
                continue
            self._teammates.published(outbox.id)
            started += 1
        return started
