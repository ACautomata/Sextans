from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

import pytest
from fastapi import HTTPException
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime_app.gate.idempotency import InMemoryIdempotencyStore
from runtime_app.graph import ReActGraph
from runtime_app.llm import ScriptedChatModel, ScriptedToolModel
from runtime_app.main import RuntimeApplication
from runtime_app.review.classifier import ScriptedReviewClassifier
from runtime_app.review.model import ClassifierVerdict
from runtime_app.review.policy import ReviewPolicy
from runtime_app.review.rules import DeterministicReviewRules
from runtime_app.runner import RunOrchestrator
from runtime_app.skills.catalog import ToolCatalog
from runtime_app.skills.registry import SkillRegistry
from sextans_contracts import (
    InterruptAction,
    InterruptResponse,
    ReviewDecision,
    RuntimeCancelRequest,
    RuntimeMessage,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    SSEEventType,
)


class FakeEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))


def build_application() -> tuple[RuntimeApplication, RunOrchestrator, FakeEventWriter, list[dict]]:
    calls: list[dict] = []

    def search(args: dict) -> dict:
        calls.append(args)
        return {"ok": True}

    skills = SkillRegistry.default()
    catalog = ToolCatalog.default()
    classifier = ScriptedReviewClassifier(
        {"search_compounds": ClassifierVerdict(ReviewDecision.ESCALATE, "需您确认")}
    )
    policy = ReviewPolicy(DeterministicReviewRules.default(skills, catalog), classifier)
    events = FakeEventWriter()
    model = ScriptedToolModel(
        turns=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_compounds",
                        "args": {"query": "成膜添加剂"},
                        "id": "call-1",
                    }
                ],
            ),
            AIMessage(content="已完成"),
        ]
    )
    graph = ReActGraph(
        model,
        tools={"search_compounds": search},
        checkpointer=InMemorySaver(),
        policy=policy,
        skills=skills,
        catalog=catalog,
        events=events,
    ).compile()
    orchestrator = RunOrchestrator(
        graph, events, idempotency=InMemoryIdempotencyStore(), skills=skills
    )
    application = RuntimeApplication()
    application._orchestrator = orchestrator
    return application, orchestrator, events, calls


def make_run_request() -> RuntimeRunRequest:
    return RuntimeRunRequest(
        session_id=uuid4(),
        tenant_id=uuid4(),
        user_id=uuid4(),
        stage="molecule",
        message=RuntimeMessage(
            id=uuid4(), seq=1, content=[{"type": "text", "text": "找成膜添加剂"}]
        ),
        request_id="req-1",
        active_skills=["molecule_screening"],
    )


def make_resume(
    run_request: RuntimeRunRequest,
    interrupt_id: str,
    *,
    key: str = "idem-1",
    action: InterruptAction = InterruptAction.CONFIRM,
) -> RuntimeResumeRequest:
    return RuntimeResumeRequest(
        session_id=run_request.session_id,
        tenant_id=run_request.tenant_id,
        user_id=run_request.user_id,
        interrupt_id=interrupt_id,
        idempotency_key=key,
        response=InterruptResponse(action=action),
        request_id="req-resume",
    )


def claims_for(request: RuntimeRunRequest) -> dict[str, Any]:
    return {"tenant_id": str(request.tenant_id), "user_id": str(request.user_id)}


async def test_resume_endpoint_accepts_once_and_dedupes_by_idempotency_key(monkeypatch) -> None:
    monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
    application, orchestrator, events, calls = build_application()
    run_request = make_run_request()
    await orchestrator.run(run_request, "run-1")
    interrupt_id = next(
        data["interrupt_id"]
        for _sid, kind, data in events.events
        if kind == SSEEventType.INTERRUPT_REQUESTED
    )
    payload = make_resume(run_request, interrupt_id, key="idem-1")

    first = await application.resume_run(
        str(run_request.session_id), payload, "idem-1", claims_for(run_request)
    )
    await asyncio.gather(*list(application._tasks))
    second = await application.resume_run(
        str(run_request.session_id), payload, "idem-1", claims_for(run_request)
    )

    assert first.run_id == second.run_id
    assert calls == [{"query": "成膜添加剂"}]
    assert len([e for e in events.events if e[1] == SSEEventType.RUN_COMPLETED]) == 1


async def test_resume_endpoint_requires_matching_idempotency_header(monkeypatch) -> None:
    monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
    application, orchestrator, events, _calls = build_application()
    run_request = make_run_request()
    await orchestrator.run(run_request, "run-1")
    interrupt_id = next(
        data["interrupt_id"]
        for _sid, kind, data in events.events
        if kind == SSEEventType.INTERRUPT_REQUESTED
    )
    payload = make_resume(run_request, interrupt_id, key="idem-1")

    with pytest.raises(HTTPException) as missing:
        await application.resume_run(
            str(run_request.session_id), payload, None, claims_for(run_request)
        )
    assert missing.value.status_code == 400

    with pytest.raises(HTTPException) as mismatch:
        await application.resume_run(
            str(run_request.session_id), payload, "other-key", claims_for(run_request)
        )
    assert mismatch.value.status_code == 400


async def test_resume_endpoint_returns_conflict_when_interrupt_not_pending(monkeypatch) -> None:
    monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
    application, _orchestrator, _events, _calls = build_application()
    run_request = make_run_request()
    payload = make_resume(run_request, "gate-missing")

    with pytest.raises(HTTPException) as conflict:
        await application.resume_run(
            str(run_request.session_id), payload, "idem-1", claims_for(run_request)
        )
    assert conflict.value.status_code == 409


async def test_resume_endpoint_rejects_tenant_and_session_mismatch(monkeypatch) -> None:
    monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
    application, _orchestrator, _events, _calls = build_application()
    run_request = make_run_request()
    payload = make_resume(run_request, "gate-1")

    with pytest.raises(HTTPException) as tenant:
        await application.resume_run(
            str(run_request.session_id), payload, "idem-1", {"tenant_id": str(uuid4())}
        )
    assert tenant.value.status_code == 403

    with pytest.raises(HTTPException) as session:
        await application.resume_run(
            str(uuid4()), payload, "idem-1", claims_for(run_request)
        )
    assert session.value.status_code == 400


async def test_cancel_endpoint_cancels_active_run_and_emits_cancelled_message(monkeypatch) -> None:
    monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
    writer = FakeEventWriter()
    model = ScriptedChatModel(delay_seconds=0.02, chunk_size=2)
    graph = ReActGraph(model, checkpointer=InMemorySaver(), events=writer).compile()
    orchestrator = RunOrchestrator(graph, writer, idempotency=InMemoryIdempotencyStore())
    application = RuntimeApplication()
    application._orchestrator = orchestrator
    run_request = make_run_request()
    accepted = await application.start_run(
        str(run_request.session_id), run_request, claims_for(run_request)
    )
    for _ in range(400):
        if any(kind == SSEEventType.MESSAGE_DELTA for _sid, kind, _data in writer.events):
            break
        await asyncio.sleep(0.005)

    cancel = RuntimeCancelRequest(
        session_id=run_request.session_id,
        tenant_id=run_request.tenant_id,
        user_id=run_request.user_id,
        run_id=accepted.run_id,
        request_id="req-cancel",
    )
    result = await application.cancel_run(
        str(run_request.session_id), cancel, claims_for(run_request)
    )
    assert result.cancelled is True
    completed = [
        data for _sid, kind, data in writer.events if kind == SSEEventType.MESSAGE_COMPLETED
    ]
    assert len(completed) == 1
    assert completed[0]["status"] == "cancelled"
    assert completed[0]["content"][0]["text"]

    again = await application.cancel_run(
        str(run_request.session_id), cancel, claims_for(run_request)
    )
    assert again.cancelled is False


async def test_cancel_endpoint_rejects_tenant_mismatch_and_wrong_run(monkeypatch) -> None:
    monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
    application, _orchestrator, _events, _calls = build_application()
    run_request = make_run_request()
    cancel = RuntimeCancelRequest(
        session_id=run_request.session_id,
        tenant_id=run_request.tenant_id,
        user_id=run_request.user_id,
        run_id="run-missing",
        request_id="req-cancel",
    )
    with pytest.raises(HTTPException) as tenant:
        await application.cancel_run(
            str(run_request.session_id), cancel, {"tenant_id": str(uuid4())}
        )
    assert tenant.value.status_code == 403
    with pytest.raises(HTTPException) as mismatch:
        await application.cancel_run(str(uuid4()), cancel, claims_for(run_request))
    assert mismatch.value.status_code == 400
    result = await application.cancel_run(
        str(run_request.session_id), cancel, claims_for(run_request)
    )
    assert result.cancelled is False
