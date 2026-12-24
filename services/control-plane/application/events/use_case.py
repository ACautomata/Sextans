from __future__ import annotations

from uuid import UUID

from sextans_common import Uuid7

from application.events.model import DispatchResult, EventInput, ReceivedEvent
from application.events.repository import EventRepository, TaskRunRelay
from application.session.repository import AgentRuntimeGateway


class ReceiveEvent:
    def __init__(self, events: EventRepository) -> None:
        self._events = events

    def execute(self, event: EventInput) -> ReceivedEvent:
        return self._events.receive(event)


def deliver_runtime_request(runtime: AgentRuntimeGateway, request) -> None:
    """Keep independent actor resumes off the main run's transport and lease."""
    resume = request.resume
    if resume is not None and resume.actor_kind == "teammate":
        runtime.resume(resume, resume.idempotency_key)
        return
    runtime.start_run(request)


class DispatchTaskEvents:
    """Claim one main run; transport stays outside the ReAct loop and transaction."""

    def __init__(self, events: EventRepository, runtime: AgentRuntimeGateway) -> None:
        self._events = events
        self._runtime = runtime

    def deliver_request(self, request) -> None:
        deliver_runtime_request(self._runtime, request)

    def deliver(self, run_id: str, decision: DispatchResult) -> DispatchResult:
        """Deliver a request whose state and Outbox row were claimed atomically."""
        if not decision.started:
            return decision
        self.deliver_request(self._events.request_for_outbox(self._events.outbox_for_run(run_id)))
        self._events.mark_run_published(run_id)
        return decision

    def execute(self, task_id: UUID, run_id: str | None = None) -> DispatchResult:
        if run_id is not None:
            decision = self._events.dispatch(task_id, run_id)
            if decision.request is None:
                existing = self._events.outbox_for_run(run_id)
                if existing is not None and existing.published_at is None:
                    self.deliver_request(self._events.request_for_outbox(existing))
                    self._events.mark_run_published(run_id)
                    return DispatchResult(run_id=run_id, started=True, queued=0)
        else:
            run_id = str(Uuid7.new())
            decision = self._events.dispatch(task_id, run_id)
        if decision.request is None:
            return DispatchResult(run_id=None, started=False, queued=0)
        self.deliver_request(decision.request)
        self._events.mark_run_published(run_id)
        return DispatchResult(run_id=run_id, started=True, queued=0)


class RelayTaskRuns:
    def __init__(self, relay: TaskRunRelay) -> None:
        self._relay = relay

    def execute(self, runtime: AgentRuntimeGateway) -> int:
        return self._relay.publish_pending(runtime)
