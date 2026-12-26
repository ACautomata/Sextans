from __future__ import annotations

from uuid import UUID

from sextans.common import Uuid7
from sextans.contracts import ActorKind

from application.events.model import DispatchResult, EventInput, ReceivedEvent
from application.events.repository import EventRepository, TaskRunRelay
from application.session.repository import AgentRuntimeGateway


class ReceiveEvent:
    def __init__(self, events: EventRepository) -> None:
        self._events = events

    def execute(self, event: EventInput) -> ReceivedEvent:
        return self._events.receive(event)


class RuntimeRequestDispatch:
    """Routes main runs and independent actor resumes to the runtime transport."""

    def __init__(self, runtime: AgentRuntimeGateway) -> None:
        self._runtime = runtime

    def deliver(self, request) -> None:
        resume = request.resume
        if resume is not None and ActorKind.is_teammate(resume.actor_kind):
            self._runtime.resume(resume, resume.idempotency_key)
            return
        self._runtime.start_run(request)


class DispatchTaskEvents:
    """Claim one main run; transport stays outside the ReAct loop and transaction."""

    def __init__(self, events: EventRepository, runtime: AgentRuntimeGateway) -> None:
        self._events = events
        self._runtime = RuntimeRequestDispatch(runtime)

    def deliver_request(self, request) -> None:
        self._runtime.deliver(request)

    def _deliver_once(self, run_id: str, request=None) -> None:
        """Deliver through the repository's Outbox row claim when available."""
        deliver_pending = getattr(self._events, "deliver_pending_run", None)
        if deliver_pending is not None:
            deliver_pending(run_id, self.deliver_request)
            return
        if request is None:
            request = self._events.request_for_outbox(self._events.outbox_for_run(run_id))
        self.deliver_request(request)
        self._events.mark_run_published(run_id)

    def deliver(self, run_id: str, decision: DispatchResult) -> DispatchResult:
        """Deliver a request whose state and Outbox row were claimed atomically."""
        if not decision.started:
            return decision
        self._deliver_once(run_id)
        return decision

    def execute(self, task_id: UUID, run_id: str | None = None) -> DispatchResult:
        if run_id is not None:
            decision = self._events.dispatch(task_id, run_id)
            if decision.request is None:
                existing = self._events.outbox_for_run(run_id)
                if existing is not None and existing.published_at is None:
                    # A concurrent relay may have published between the read
                    # above and our delivery lock; only one request is sent.
                    self._deliver_once(run_id, self._events.request_for_outbox(existing))
                    return DispatchResult(run_id=run_id, started=True, queued=0)
        else:
            run_id = str(Uuid7.new())
            decision = self._events.dispatch(task_id, run_id)
        if decision.request is None:
            return DispatchResult(run_id=None, started=False, queued=0)
        self._deliver_once(run_id, decision.request)
        return DispatchResult(run_id=run_id, started=True, queued=0)


class RelayTaskRuns:
    def __init__(self, relay: TaskRunRelay) -> None:
        self._relay = relay

    def execute(self, runtime: AgentRuntimeGateway) -> int:
        return self._relay.publish_pending(runtime)
