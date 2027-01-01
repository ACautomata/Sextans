from __future__ import annotations

import asyncio
import logging
import os
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.collaboration import TeammateRunCoordinator
from runtime.app.config import Settings
from runtime.app.gate.idempotency import (
    IdempotencyStore,
    InMemoryIdempotencyStore,
    ResumeReservation,
)
from runtime.app.gate.postgres_idempotency import OperationResumeReceiptStore
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedChatModel, ScriptedToolModel
from runtime.app.main import RuntimeApplication
from runtime.app.operations import InMemoryOperationStore
from runtime.app.review.classifier import ScriptedReviewClassifier
from runtime.app.review.model import ClassifierVerdict
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.runner import RunOrchestrator
from runtime.app.runs import RunRegistry
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from sextans.common import InternalToken
from sextans.contracts import (
    ErrorCode,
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


class FakeOrchestrator:
    def __init__(self) -> None:
        self.calls: list[tuple[RuntimeRunRequest, str]] = []

    async def run(self, payload: RuntimeRunRequest, run_id: str) -> None:
        self.calls.append((payload, run_id))

    async def report_failure(self, *args: Any, **kwargs: Any) -> None:
        return None


class BlockingOrchestrator:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, payload: RuntimeRunRequest, run_id: str) -> None:
        self.started.set()
        await self.release.wait()

    async def begin_resume(
        self,
        payload: RuntimeResumeRequest,
        run_id: str,
        *,
        actor_is_cancelled: bool = False,
    ) -> ResumeReservation:
        return ResumeReservation(run_id, acquired=True)

    async def execute_resume(
        self, payload: RuntimeResumeRequest, run_id: str, **kwargs: Any
    ) -> None:
        self.started.set()
        await self.release.wait()

    async def discard_resume(self, payload: RuntimeResumeRequest, attempt_id: str) -> None:
        return None

    async def launch_resume(self, payload: RuntimeResumeRequest, attempt_id: str) -> None:
        return None

    async def report_failure(self, *args: Any, **kwargs: Any) -> None:
        return None


class ExplodingSkills:
    def all(self) -> list[Any]:
        raise RuntimeError("skill registry corrupted")


class RecordingInflightStore:
    def __init__(self) -> None:
        self.added: list[tuple[str, str, str]] = []
        self.removed: list[tuple[str, str]] = []

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def add(self, session_id: str, run_id: str, tenant_id: str) -> None:
        self.added.append((session_id, run_id, tenant_id))

    async def remove(self, session_id: str, run_id: str) -> None:
        self.removed.append((session_id, run_id))

    async def claim_orphans(self) -> list:
        return []


class BlockingInflightStore:
    """Inflight store that pauses run registration until the test releases it."""

    def __init__(self) -> None:
        self._delegate = RecordingInflightStore()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    @property
    def added(self) -> list[tuple[str, str, str]]:
        return self._delegate.added

    @property
    def removed(self) -> list[tuple[str, str]]:
        return self._delegate.removed

    async def start(self) -> None:
        await self._delegate.start()

    async def close(self) -> None:
        await self._delegate.close()

    async def add(self, session_id: str, run_id: str, tenant_id: str) -> None:
        await self._delegate.add(session_id, run_id, tenant_id)
        self.entered.set()
        await self.release.wait()

    async def remove(self, session_id: str, run_id: str) -> None:
        await self._delegate.remove(session_id, run_id)

    async def claim_orphans(self) -> list:
        return await self._delegate.claim_orphans()


class TestRuntimeHttp:
    async def test_handoff_draft_route_and_scope_are_not_served(self) -> None:
        assert not hasattr(RuntimeApplication, "SCOPE_HANDOFF_DRAFT")
        runtime = RuntimeApplication()
        transport = httpx.ASGITransport(app=runtime.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                f"/internal/sessions/{uuid4()}/handoff-draft", json={}
            )
        assert response.status_code == 404

    def build_application(
        self, idempotency: IdempotencyStore | None = None,
    ) -> tuple[RuntimeApplication, RunOrchestrator, FakeEventWriter, list[dict]]:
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
        orchestrator = RunOrchestrator(graph, events, idempotency=idempotency, skills=skills)
        application = RuntimeApplication()
        application._orchestrator = orchestrator
        return application, orchestrator, events, calls

    def make_run_request(self) -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": "找成膜添加剂"}]
            ),
            request_id="req-1",
            active_skills=["molecule_screening"],
        )

    def make_resume(
        self,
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

    def auth_for(
        self,
        request: RuntimeRunRequest,
        *,
        scope: str = "runtime:run",
        tenant_id: str | None = None,
        secret: str | None = None,
        actor_kind: str = "main_assistant",
        actor_id: str = "main",
    ) -> str:
        token = InternalToken.issue(
            secret=secret or os.environ["INTERNAL_JWT_SECRET"],
            tenant_id=tenant_id or str(request.tenant_id),
            user_id=str(request.user_id),
            request_id=request.request_id,
            scope=scope,
            actor_kind=actor_kind,
            actor_id=actor_id,
        )
        return f"Bearer {token}"

    def make_settings(self, secret: str = "injected-secret", **overrides: Any) -> Settings:
        return Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": secret,
                "ALLOW_DEV_DEFAULTS": "true",
                "LLM_PROVIDER": "scripted",
                **{key.upper(): str(value) for key, value in overrides.items()},
            }
        )

    async def test_start_run_rejects_when_concurrency_limit_reached(self) -> None:
        runtime = RuntimeApplication(settings=self.make_settings(max_concurrent_runs=1))
        orchestrator = BlockingOrchestrator()
        runtime._orchestrator = orchestrator
        first = self.make_run_request()
        second = self.make_run_request()

        accepted = await runtime.start_run(
            str(first.session_id),
            first,
            self.auth_for(first, secret="injected-secret"),
        )
        await orchestrator.started.wait()
        with pytest.raises(HTTPException) as rejected:
            await runtime.start_run(
                str(second.session_id),
                second,
                self.auth_for(second, secret="injected-secret"),
            )
        assert rejected.value.status_code == 429

        orchestrator.release.set()
        await asyncio.gather(*list(runtime._runs.tasks))
        retried = await runtime.start_run(
            str(second.session_id),
            second,
            self.auth_for(second, secret="injected-secret"),
        )
        assert retried.run_id
        await asyncio.gather(*list(runtime._runs.tasks))
        assert accepted.run_id != retried.run_id

    async def test_resume_run_rejects_when_concurrency_limit_reached(self) -> None:
        runtime = RuntimeApplication(settings=self.make_settings(max_concurrent_runs=1))
        orchestrator = BlockingOrchestrator()
        runtime._orchestrator = orchestrator
        active = self.make_run_request()
        await runtime.start_run(
            str(active.session_id),
            active,
            self.auth_for(active, secret="injected-secret"),
        )
        await orchestrator.started.wait()

        resume_request = self.make_run_request()
        payload = self.make_resume(resume_request, "gate-1", key="idem-1")
        with pytest.raises(HTTPException) as rejected:
            await runtime.resume_run(
                str(resume_request.session_id),
                payload,
                "idem-1",
                self.auth_for(resume_request, scope="runtime:resume", secret="injected-secret"),
            )
        assert rejected.value.status_code == 429
        orchestrator.release.set()
        await asyncio.gather(*list(runtime._runs.tasks))

    async def test_unexpected_run_failure_emits_error_event_and_logs(self, caplog) -> None:
        writer = FakeEventWriter()
        graph = ReActGraph(
            ScriptedChatModel(delay_seconds=0), checkpointer=InMemorySaver()
        ).compile()
        orchestrator = RunOrchestrator(graph, writer, skills=ExplodingSkills())
        runtime = RuntimeApplication(settings=self.make_settings())
        runtime._orchestrator = orchestrator
        request = self.make_run_request()

        with caplog.at_level(logging.ERROR):
            await runtime.start_run(
                str(request.session_id),
                request,
                self.auth_for(request, secret="injected-secret"),
            )
            await asyncio.gather(*list(runtime._runs.tasks))

        errors = [data for _sid, kind, data in writer.events if kind == SSEEventType.ERROR]
        assert len(errors) == 1
        assert errors[0]["tenant_id"] == str(request.tenant_id)
        assert errors[0]["code"] == ErrorCode.INTERNAL.value
        assert errors[0]["message"] == "回复生成失败，请重试"
        statuses = [
            data for _sid, kind, data in writer.events if kind == SSEEventType.SESSION_STATUS
        ]
        assert statuses[-1]["status"] == "idle"
        completed = [
            data for _sid, kind, data in writer.events if kind == SSEEventType.RUN_COMPLETED
        ]
        assert completed[-1]["status"] == "error"
        assert any(
            "skill registry corrupted" in str(record.exc_info)
            or "skill registry corrupted" in record.getMessage()
            for record in caplog.records
        )

    def test_settings_read_max_concurrent_runs(self) -> None:
        settings = self.make_settings(max_concurrent_runs=3)
        assert settings.max_concurrent_runs == 3
        assert self.make_settings().max_concurrent_runs == 8

    def test_run_endpoint_uses_injected_secret_without_reading_env(self, monkeypatch) -> None:
        settings = self.make_settings("injected-secret")
        monkeypatch.setenv("INTERNAL_JWT_SECRET", "env-secret")
        monkeypatch.setattr(
            Settings,
            "from_env",
            lambda *args, **kwargs: pytest.fail("Settings.from_env must not be called"),
        )
        runtime = RuntimeApplication(settings=settings)
        orchestrator = FakeOrchestrator()
        runtime._orchestrator = orchestrator
        client = TestClient(runtime.app)
        request = self.make_run_request()
        url = f"/internal/sessions/{request.session_id}/runs"
        body = request.model_dump(mode="json")

        missing = client.post(url, json=body)
        assert missing.status_code == 401

        wrong_secret = client.post(
            url,
            json=body,
            headers={"Authorization": self.auth_for(request, secret="env-secret")},
        )
        assert wrong_secret.status_code == 401

        accepted = client.post(
            url,
            json=body,
            headers={"Authorization": self.auth_for(request, secret="injected-secret")},
        )
        assert accepted.status_code == 202
        assert accepted.json()["run_id"]
        assert len(orchestrator.calls) == 1

    def test_run_endpoint_honors_preallocated_run_id(self) -> None:
        runtime = RuntimeApplication(settings=self.make_settings("injected-secret"))
        orchestrator = FakeOrchestrator()
        runtime._orchestrator = orchestrator
        client = TestClient(runtime.app)
        request = self.make_run_request().model_copy(update={"run_id": "run-preallocated"})
        response = client.post(
            f"/internal/sessions/{request.session_id}/runs",
            json=request.model_dump(mode="json"),
            headers={"Authorization": self.auth_for(request, secret="injected-secret")},
        )
        assert response.status_code == 202
        assert response.json()["run_id"] == "run-preallocated"
        assert orchestrator.calls[0][1] == "run-preallocated"

    async def test_resume_endpoint_honors_preallocated_run_id(self, monkeypatch) -> None:
        monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
        application, orchestrator, events, _calls = self.build_application()
        run_request = self.make_run_request()
        await orchestrator.run(run_request, "run-1")
        interrupt_id = next(
            data["interrupt_id"]
            for _sid, kind, data in events.events
            if kind == SSEEventType.INTERRUPT_REQUESTED
        )
        payload = self.make_resume(run_request, interrupt_id, key="idem-allocated").model_copy(
            update={"run_id": "run-resume-allocated"}
        )

        accepted = await application.resume_run(
            str(run_request.session_id),
            payload,
            "idem-allocated",
            self.auth_for(run_request, scope="runtime:resume"),
        )
        await asyncio.gather(*list(application._runs.tasks))

        assert accepted.run_id == "run-resume-allocated"
        assert events.events[-1][1] in (
            SSEEventType.RUN_COMPLETED,
            SSEEventType.MESSAGE_COMPLETED,
        )

    def test_run_endpoint_rejects_tenant_mismatch_with_403(self) -> None:
        runtime = RuntimeApplication(settings=self.make_settings("injected-secret"))
        runtime._orchestrator = FakeOrchestrator()
        client = TestClient(runtime.app)
        request = self.make_run_request()
        url = f"/internal/sessions/{request.session_id}/runs"
        response = client.post(
            url,
            json=request.model_dump(mode="json"),
            headers={
                "Authorization": self.auth_for(
                    request, secret="injected-secret", tenant_id=str(uuid4())
                )
            },
        )
        assert response.status_code == 403

    async def test_resume_endpoint_accepts_once_and_dedupes_by_idempotency_key(
        self, monkeypatch
    ) -> None:
        monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
        application, orchestrator, events, calls = self.build_application()
        run_request = self.make_run_request()
        await orchestrator.run(run_request, "run-1")
        interrupt_id = next(
            data["interrupt_id"]
            for _sid, kind, data in events.events
            if kind == SSEEventType.INTERRUPT_REQUESTED
        )
        payload = self.make_resume(run_request, interrupt_id, key="idem-1")

        first = await application.resume_run(
            str(run_request.session_id),
            payload,
            "idem-1",
            self.auth_for(run_request, scope="runtime:resume"),
        )
        await asyncio.gather(*list(application._runs.tasks))
        second = await application.resume_run(
            str(run_request.session_id),
            payload,
            "idem-1",
            self.auth_for(run_request, scope="runtime:resume"),
        )

        assert first.run_id == second.run_id
        assert calls == [{"query": "成膜添加剂"}]
        completions = [
            data for _sid, kind, data in events.events if kind == SSEEventType.RUN_COMPLETED
        ]
        # The interrupted run reports waiting to release its lease; the idempotent
        # replay must not produce a second terminal completion.
        assert [event["status"] for event in completions] == ["waiting", "completed"]

    @pytest.mark.parametrize("disconnect", [None, "before_commit", "after_commit"])
    async def test_redelivery_of_allocated_resume_cannot_repeat_or_change_its_gate(
        self, monkeypatch, disconnect
    ) -> None:
        monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
        store = None
        if disconnect:
            operations = InMemoryOperationStore()
            complete = operations.complete

            async def lose_connection(operation, event_id):
                monkeypatch.setattr(operations, "complete", complete)
                if disconnect == "after_commit":
                    await complete(operation, event_id)
                raise ConnectionError("database connection lost")

            monkeypatch.setattr(operations, "complete", lose_connection)
            store = OperationResumeReceiptStore(operations)
        application, orchestrator, events, calls = self.build_application(store)
        request = self.make_run_request()
        await orchestrator.run(request, "initial")
        gate = next(
            data["interrupt_id"]
            for _sid, kind, data in events.events
            if kind == SSEEventType.INTERRUPT_REQUESTED
        )
        payload = self.make_resume(request, gate).model_copy(update={"run_id": "reserved"})
        auth = self.auth_for(request, scope="runtime:resume")

        async def submit(body):
            result = await application.resume_run(
                str(request.session_id), body, body.idempotency_key, auth
            )
            await asyncio.gather(*list(application._runs.tasks))
            return result.run_id

        if disconnect == "before_commit":
            with pytest.raises(ConnectionError):
                await submit(payload)
            assert not calls
        assert await submit(payload) == "reserved"
        first_events = list(events.events)
        assert await submit(payload) == "reserved"
        assert events.events == first_events
        for update in (
            {"interrupt_id": "different"},
            {"response": InterruptResponse(action=InterruptAction.REJECT)},
            {"response": InterruptResponse(action=InterruptAction.EDIT, args={"limit": 2})},
        ):
            with pytest.raises(HTTPException) as error:
                await submit(payload.model_copy(update=update))
            assert error.value.status_code == 409
        assert calls == [{"query": "成膜添加剂"}]
        assert events.events == first_events

    async def test_retry_before_registration_is_not_a_successful_resume(self, monkeypatch) -> None:
        monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
        application, orchestrator, events, calls = self.build_application()
        request = self.make_run_request()
        await orchestrator.run(request, "initial")
        gate = next(
            data["interrupt_id"]
            for _sid, kind, data in events.events
            if kind == SSEEventType.INTERRUPT_REQUESTED
        )
        payload = self.make_resume(request, gate).model_copy(update={"run_id": "reserved"})
        auth = self.auth_for(request, scope="runtime:resume")
        registration = BlockingInflightStore()
        application._runs = RunRegistry(inflight=registration)

        async def submit():
            return await application.resume_run(
                str(request.session_id), payload, payload.idempotency_key, auth
            )

        first = asyncio.create_task(submit())
        try:
            await asyncio.wait_for(registration.entered.wait(), timeout=3)
            with pytest.raises(HTTPException) as pending:
                await submit()
            assert pending.value.status_code == 503
            assert not calls
        finally:
            registration.release.set()
            await first
            await asyncio.gather(*list(application._runs.tasks))
        assert (await submit()).run_id == "reserved"
        assert calls == [{"query": "成膜添加剂"}]

    async def test_resume_endpoint_requires_matching_idempotency_header(self, monkeypatch) -> None:
        monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
        application, orchestrator, events, _calls = self.build_application()
        run_request = self.make_run_request()
        await orchestrator.run(run_request, "run-1")
        interrupt_id = next(
            data["interrupt_id"]
            for _sid, kind, data in events.events
            if kind == SSEEventType.INTERRUPT_REQUESTED
        )
        payload = self.make_resume(run_request, interrupt_id, key="idem-1")

        with pytest.raises(HTTPException) as missing:
            await application.resume_run(
                str(run_request.session_id),
                payload,
                None,
                self.auth_for(run_request, scope="runtime:resume"),
            )
        assert missing.value.status_code == 400

        with pytest.raises(HTTPException) as mismatch:
            await application.resume_run(
                str(run_request.session_id),
                payload,
                "other-key",
                self.auth_for(run_request, scope="runtime:resume"),
            )
        assert mismatch.value.status_code == 400

    async def test_resume_endpoint_returns_conflict_when_interrupt_not_pending(
        self, monkeypatch
    ) -> None:
        monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
        application, _orchestrator, _events, _calls = self.build_application()
        run_request = self.make_run_request()
        payload = self.make_resume(run_request, "gate-missing")

        with pytest.raises(HTTPException) as conflict:
            await application.resume_run(
                str(run_request.session_id),
                payload,
                "idem-1",
                self.auth_for(run_request, scope="runtime:resume"),
            )
        assert conflict.value.status_code == 409

    async def test_resume_endpoint_rejects_tenant_and_session_mismatch(self, monkeypatch) -> None:
        monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
        application, _orchestrator, _events, _calls = self.build_application()
        run_request = self.make_run_request()
        payload = self.make_resume(run_request, "gate-1")

        with pytest.raises(HTTPException) as tenant:
            await application.resume_run(
                str(run_request.session_id),
                payload,
                "idem-1",
                self.auth_for(run_request, scope="runtime:resume", tenant_id=str(uuid4())),
            )
        assert tenant.value.status_code == 403

        with pytest.raises(HTTPException) as session:
            await application.resume_run(
                str(uuid4()),
                payload,
                "idem-1",
                self.auth_for(run_request, scope="runtime:resume"),
            )
        assert session.value.status_code == 400

    async def test_cancel_endpoint_cancels_active_run_and_emits_cancelled_message(
        self, monkeypatch
    ) -> None:
        monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
        writer = FakeEventWriter()
        model = ScriptedChatModel(delay_seconds=0.02, chunk_size=2)
        graph = ReActGraph(model, checkpointer=InMemorySaver(), events=writer).compile()
        orchestrator = RunOrchestrator(graph, writer, idempotency=InMemoryIdempotencyStore())
        application = RuntimeApplication()
        application._orchestrator = orchestrator
        run_request = self.make_run_request()
        accepted = await application.start_run(
            str(run_request.session_id),
            run_request,
            self.auth_for(run_request, scope="runtime:run"),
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
            str(run_request.session_id),
            cancel,
            self.auth_for(run_request, scope="runtime:cancel"),
        )
        assert result.cancelled is True
        completed = [
            data for _sid, kind, data in writer.events if kind == SSEEventType.MESSAGE_COMPLETED
        ]
        assert len(completed) == 1
        assert completed[0]["status"] == "cancelled"
        assert completed[0]["content"][0]["text"]

        again = await application.cancel_run(
            str(run_request.session_id),
            cancel,
            self.auth_for(run_request, scope="runtime:cancel"),
        )
        assert again.cancelled is False

    async def test_main_session_accepts_a_new_message_after_cancelling_previous_run(self) -> None:
        application = RuntimeApplication()
        application._orchestrator = BlockingOrchestrator()
        request = self.make_run_request()
        first = await application.start_run(
            str(request.session_id), request, self.auth_for(request)
        )
        cancelled = RuntimeCancelRequest(
            session_id=request.session_id,
            tenant_id=request.tenant_id,
            user_id=request.user_id,
            run_id=first.run_id,
            request_id="stop-main",
        )
        await application.cancel_run(
            str(request.session_id), cancelled, self.auth_for(request, scope="runtime:cancel")
        )

        followup = request.model_copy(
            update={
                "message": RuntimeMessage(
                    id=uuid4(), seq=2, content=[{"type": "text", "text": "继续新的用户请求"}]
                ),
                "request_id": "new-user-message",
            }
        )
        second = await application.start_run(
            str(request.session_id), followup, self.auth_for(followup)
        )
        assert second.run_id != first.run_id
        assert application._runs.active_run_id(str(request.session_id)) == second.run_id
        await application._runs.aclose()

    async def test_http_rejected_teammate_gate_has_no_side_effect(self) -> None:
        application, orchestrator, events, calls = self.build_application()
        application._teammates = TeammateRunCoordinator(orchestrator)
        execution_id = f"teammate:{uuid4()}"
        request = self.make_run_request().model_copy(
            update={
                "session_kind": "research_task",
                "execution_id": execution_id,
                "actor_kind": "teammate",
                "actor_id": execution_id,
                "allowed_tools": ["search_compounds"],
            }
        )
        headers = {
            "Authorization": self.auth_for(request, actor_kind="teammate", actor_id=execution_id)
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application.app), base_url="http://runtime"
        ) as client:
            response = await client.post(
                f"/internal/sessions/{request.session_id}/runs",
                json=request.model_dump(mode="json"),
                headers=headers,
            )
            assert response.status_code == 202, response.text
            await asyncio.gather(*list(application._teammate_runs.tasks))
            for _ in range(100):
                snapshot = await orchestrator._graph.aget_state(
                    {"configurable": {"thread_id": execution_id}}
                )
                if snapshot.interrupts:
                    break
                await asyncio.sleep(0.01)
            interrupt_id = snapshot.interrupts[0].value["interrupt_id"]
            resume = self.make_resume(
                request, interrupt_id, action=InterruptAction.REJECT
            ).model_copy(
                update={
                    "execution_id": execution_id,
                    "actor_kind": "teammate",
                    "actor_id": execution_id,
                }
            )
            response = await client.post(
                f"/internal/sessions/{request.session_id}/resumes",
                json=resume.model_dump(mode="json"),
                headers={
                    "Authorization": self.auth_for(request, scope="runtime:resume"),
                    "Idempotency-Key": resume.idempotency_key,
                },
            )
            forged = InternalToken.issue(
                secret=os.environ["INTERNAL_JWT_SECRET"],
                tenant_id=str(request.tenant_id),
                user_id=str(request.user_id),
                request_id=resume.request_id,
                scope="runtime:resume",
                actor_kind="main_assistant",
                actor_id="main",
            )
            forbidden = await client.post(
                f"/internal/sessions/{request.session_id}/resumes",
                json=resume.model_dump(mode="json"),
                headers={
                    "Authorization": f"Bearer {forged}",
                    "Idempotency-Key": resume.idempotency_key,
                },
            )
            assert forbidden.status_code == 403
            response = await client.post(
                f"/internal/sessions/{request.session_id}/resumes",
                json=resume.model_dump(mode="json"),
                headers={
                    "Authorization": self.auth_for(
                        request,
                        scope="runtime:resume",
                        actor_kind="teammate",
                        actor_id=execution_id,
                    ),
                    "Idempotency-Key": resume.idempotency_key,
                },
            )
            assert response.status_code == 202, response.text
            resumed_run_id = response.json()["run_id"]
            await asyncio.gather(*list(application._teammate_runs.tasks))
            assert calls == []
            assert any(
                kind == SSEEventType.INTERRUPT_RESOLVED
                and data["decisions"][0]["decision"] == "deny"
                for _session, kind, data in events.events
            )
        resumed_events = [
            (kind, data)
            for _session, kind, data in events.events
            if data.get("run_id") == resumed_run_id
            and kind in {SSEEventType.SESSION_STATUS, SSEEventType.RUN_COMPLETED}
        ]
        assert resumed_events
        assert all(
            data["actor_kind"] == "teammate" and data["actor_id"] == execution_id
            for _kind, data in resumed_events
        ), resumed_events
        await application._teammate_runs.aclose()

    async def test_cancel_endpoint_rejects_tenant_mismatch_and_wrong_run(self, monkeypatch) -> None:
        monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
        application, _orchestrator, _events, _calls = self.build_application()
        run_request = self.make_run_request()
        cancel = RuntimeCancelRequest(
            session_id=run_request.session_id,
            tenant_id=run_request.tenant_id,
            user_id=run_request.user_id,
            run_id="run-missing",
            request_id="req-cancel",
        )
        with pytest.raises(HTTPException) as tenant:
            await application.cancel_run(
                str(run_request.session_id),
                cancel,
                self.auth_for(run_request, scope="runtime:cancel", tenant_id=str(uuid4())),
            )
        assert tenant.value.status_code == 403
        with pytest.raises(HTTPException) as mismatch:
            await application.cancel_run(
                str(uuid4()), cancel, self.auth_for(run_request, scope="runtime:cancel")
            )
        assert mismatch.value.status_code == 400
        result = await application.cancel_run(
            str(run_request.session_id),
            cancel,
            self.auth_for(run_request, scope="runtime:cancel"),
        )
        assert result.cancelled is False

    def test_settings_read_inflight_reconcile_interval(self) -> None:
        settings = self.make_settings(inflight_reconcile_interval_seconds=5)
        assert settings.inflight_reconcile_interval_seconds == 5.0
        assert self.make_settings().inflight_reconcile_interval_seconds == 30.0

    async def test_start_run_records_inflight_run_before_returning_accepted(self) -> None:
        store = RecordingInflightStore()
        runtime = RuntimeApplication(settings=self.make_settings())
        runtime._runs = RunRegistry(inflight=store)
        orchestrator = BlockingOrchestrator()
        runtime._orchestrator = orchestrator
        request = self.make_run_request()

        accepted = await runtime.start_run(
            str(request.session_id),
            request,
            self.auth_for(request, secret="injected-secret"),
        )

        assert store.added == [(str(request.session_id), accepted.run_id, str(request.tenant_id))]
        assert store.removed == []
        orchestrator.release.set()
        await asyncio.gather(*list(runtime._runs.tasks))
        assert store.removed == [(str(request.session_id), accepted.run_id)]

    async def test_unified_human_decision_resumes_gate_but_completion_does_not(
        self, monkeypatch
    ) -> None:
        application, orchestrator, events, _calls = self.build_application()
        run_request = self.make_run_request()
        run_request.session_kind = "research_task"
        monkeypatch.setattr(
            application,
            "verify_token",
            lambda *_args: {"tenant_id": str(run_request.tenant_id)},
        )
        await application.start_run(str(run_request.session_id), run_request)
        await asyncio.gather(*list(application._runs.tasks))
        snapshot = await orchestrator._graph.aget_state(
            orchestrator._config(run_request.session_id)
        )
        assert snapshot.interrupts
        gated_request = run_request.model_copy(deep=True)
        gated_request.message = None
        gated_request.wakeups = [
            {
                "event_id": "completion-gated",
                "operation_id": "op-gated",
                "tool_call_id": "call-gated",
                "tool_name": "compute_properties",
                "correlation_id": "op-gated",
                "status": "completed",
                "output": {"ok": True},
            }
        ]
        await application.start_run(str(run_request.session_id), gated_request)
        await asyncio.gather(*list(application._runs.tasks))
        snapshot = await orchestrator._graph.aget_state(
            orchestrator._config(run_request.session_id)
        )
        assert snapshot.interrupts

        gated_request.wakeups = []
        gated_request.resume = self.make_resume(
            run_request, snapshot.interrupts[0].value["interrupt_id"]
        )
        gated_request.run_id = "human-resume-run"
        accepted = await application.start_run(str(run_request.session_id), gated_request)
        await asyncio.gather(*list(application._runs.tasks))
        snapshot = await orchestrator._graph.aget_state(
            orchestrator._config(run_request.session_id)
        )
        assert not snapshot.interrupts
        assert accepted.run_id == gated_request.run_id
        assert any(
            kind == SSEEventType.MESSAGE_COMPLETED and data["content"][0]["text"] == "已完成"
            for _session, kind, data in events.events
        )

    async def test_cancel_arriving_during_claim_window_reports_not_cancelled_and_prevents_run_start(
        self,
    ) -> None:
        store = BlockingInflightStore()
        runtime = RuntimeApplication(settings=self.make_settings())
        runtime._runs = RunRegistry(inflight=store)
        orchestrator = BlockingOrchestrator()
        runtime._orchestrator = orchestrator
        request = self.make_run_request().model_copy(update={"run_id": "run-preallocated"})

        starting = asyncio.create_task(
            runtime.start_run(
                str(request.session_id),
                request,
                self.auth_for(request, secret="injected-secret"),
            )
        )
        await asyncio.wait_for(store.entered.wait(), timeout=1)
        cancel = RuntimeCancelRequest(
            session_id=request.session_id,
            tenant_id=request.tenant_id,
            user_id=request.user_id,
            run_id="run-preallocated",
            request_id="req-cancel",
        )
        result = await runtime.cancel_run(
            str(request.session_id),
            cancel,
            self.auth_for(request, scope="runtime:cancel", secret="injected-secret"),
        )
        assert result.cancelled is False
        store.release.set()
        with pytest.raises(HTTPException) as conflict:
            await asyncio.wait_for(starting, timeout=1)
        assert conflict.value.status_code == 409
        assert orchestrator.started.is_set() is False
        assert store.removed == [(str(request.session_id), "run-preallocated")]
        await runtime._runs.aclose()
