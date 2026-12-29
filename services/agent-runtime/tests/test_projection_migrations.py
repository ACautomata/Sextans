from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.archive.memory import InMemoryArchiveRecorder
from runtime.app.compaction.model import (
    BackfillRequest,
    CompactionConfig,
    ContextProjection,
    RebuildBatchResult,
    RebuildResult,
)
from runtime.app.compaction.rebuild import ProjectionRebuilder
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.compaction.repository import (
    InMemoryProjectionRepository,
    RecorderArchiveSequenceLookup,
    TrajectoryContentReader,
)
from runtime.app.compaction.use_case import ContextCompactor
from runtime.app.config import Settings
from runtime.app.context import ContextBudget
from runtime.app.main import RuntimeApplication
from runtime.app.projection_api import (
    BackfillProjectionHttpRequest,
    BackfillProjectionHttpResponse,
)
from runtime.app.projection_tasks import ProjectionTaskConfig
from sextans.common import InternalToken

ROOT = Path(__file__).resolve().parents[3]


class HttpBackfillScenario:
    def __init__(self) -> None:
        self.secret = "injected-http-backfill-secret-0123456789"
        self.archive = InMemoryArchiveRecorder()
        self.budget = ContextBudget(max_tokens=1800, tool_output_max_chars=12000)
        self.source_repo = InMemoryProjectionRepository()
        self.target_repo = InMemoryProjectionRepository()
        self.session_id = uuid4()
        self.thread_id = str(self.session_id)
        self.tenant_id = uuid4()
        self.from_seq = 1
        self.to_seq = 1

    async def prepare(self) -> None:
        capture = ArchiveCapture(self.archive)
        compactor = ContextCompactor(
            config=CompactionConfig(trigger_fraction=0.55, tail_fraction=0.20),
            repository=self.source_repo,
            sequence_lookup=RecorderArchiveSequenceLookup(self.archive),
            trajectory=capture,
            context_budget=self.budget,
            content_reader=TrajectoryContentReader(capture),
            algorithm_registry=AlgorithmRegistry.default(self.budget),
        )
        messages: list[AnyMessage] = [
            HumanMessage(
                content="研发目标：背填验证。约束：温度不得超过 80 度。",
                id="bf-u1",
            ),
            AIMessage(content="确认采用 B 工艺。", id="bf-a1"),
            HumanMessage(content="补充约束：压力保持常压。" * 30, id="bf-u2"),
            HumanMessage(
                content="请继续评估批次差异并给出下一步建议。" * 50,
                id="bf-u-tail",
            ),
        ]
        state: dict[str, Any] = {
            "messages": messages,
            "session_id": str(self.session_id),
            "tenant_id": str(self.tenant_id),
            "user_id": str(uuid4()),
            "run_id": "run-http-backfill",
            "request_id": "req-http-backfill",
            "actor_kind": "main_assistant",
            "actor_id": "main",
        }
        view = await compactor.view_for(state, "系统提示", [], thread_id=self.thread_id)
        assert view is not None and view.projection is not None
        self.from_seq = view.projection.from_seq
        self.to_seq = view.projection.to_seq

    def settings(self) -> Settings:
        return Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": self.secret,
                "ALLOW_DEV_DEFAULTS": "true",
                "LLM_PROVIDER": "scripted",
            }
        )

    def token(
        self,
        *,
        scope: str = "runtime:projection_rebuild",
        tenant_id: str | None = None,
    ) -> str:
        return InternalToken.issue(
            secret=self.secret,
            tenant_id=tenant_id or str(self.tenant_id),
            user_id=str(uuid4()),
            request_id=f"req-{uuid4()}",
            scope=scope,
            actor_kind="main_assistant",
            actor_id="main",
        )

    def payload(self, **overrides: Any) -> dict[str, Any]:
        data: dict[str, Any] = {
            "tenant_id": str(self.tenant_id),
            "thread_id": self.thread_id,
            "ranges": [[self.from_seq, self.to_seq]],
        }
        data.update(overrides)
        return data

    def make_runtime(self, *, with_rebuilder: bool = True) -> RuntimeApplication:
        runtime = RuntimeApplication(settings=self.settings())
        if with_rebuilder:
            runtime.projection_rebuilder = ProjectionRebuilder(
                repository=self.target_repo,
                archive=self.archive,
                registry=AlgorithmRegistry.default(self.budget),
            )
        return runtime


class TestBackfillDomainAndDtos:
    def test_backfill_request_rejects_dry_run_activate_and_bad_ranges(self) -> None:
        with pytest.raises(ValueError):
            BackfillRequest(
                session_id=uuid4(),
                thread_id="t-1",
                ranges=((0, 5),),
            )
        with pytest.raises(ValueError):
            BackfillRequest(
                session_id=uuid4(),
                thread_id="t-1",
                dry_run=True,
                activate=True,
            )

    def test_http_dto_maps_dry_run_and_defaults_thread_to_session(self) -> None:
        dto = BackfillProjectionHttpRequest(
            tenant_id=uuid4(),
            thread_id="thread-bf",
            dry_run=True,
        )
        session_id = UUID(int=99)
        domain = dto.to_domain(session_id)
        assert isinstance(domain, BackfillRequest)
        assert domain.dry_run is True
        assert domain.activate is False
        assert domain.ranges == ()

        batch = RebuildBatchResult(
            algorithm_version="context-projection-v2",
            results=(),
            dry_run=True,
        )
        response = BackfillProjectionHttpResponse.from_batch(batch)
        assert response.dry_run is True
        assert response.count == 0
        assert response.algorithm_version == "context-projection-v2"
        item = BackfillProjectionHttpResponse.from_batch(
            RebuildBatchResult(
                algorithm_version="context-projection-v2",
                results=(
                    RebuildResult(
                        projection=self._sample_projection(
                            domain.session_id, domain.thread_id
                        ),
                        inserted=False,
                        activated=False,
                        dry_run=True,
                    ),
                ),
                dry_run=True,
            )
        )
        assert item.results[0].dry_run is True

    @staticmethod
    def _sample_projection(session_id: UUID, thread_id: str) -> ContextProjection:
        return ContextProjection(
            projection_id=uuid4(),
            session_id=session_id,
            thread_id=thread_id,
            actor_kind="main_assistant",
            actor_id="main",
            from_seq=1,
            to_seq=3,
            tail_start_sequence=4,
            tail_start_message_id="m4",
            last_covered_message_id="m3",
            covered_message_ids=(),
            kept_message_ids=("m4",),
            head_opening="head",
            content_text="body",
            content_hash="a" * 64,
            algorithm_version="context-projection-v2",
            trigger_source="auto",
            token_count=10,
            tokens_before=100,
            tokens_after=20,
            replaced_record_ids=(),
            audit_metadata={},
        )


class TestProjectionBackfillHttpEndpoint:
    async def test_backfill_http_auth_validation_dry_run_and_repeatability(self) -> None:
        scenario = HttpBackfillScenario()
        await scenario.prepare()
        runtime = scenario.make_runtime()
        url = f"/internal/sessions/{scenario.session_id}/projections/backfill"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=runtime.app), base_url="http://runtime"
        ) as client:
            unauth = await client.post(url, json=scenario.payload())
            assert unauth.status_code == 401

            wrong_scope = await client.post(
                url,
                json=scenario.payload(),
                headers={
                    "Authorization": f"Bearer {scenario.token(scope='runtime:run')}"
                },
            )
            assert wrong_scope.status_code == 401

            wrong_tenant = await client.post(
                url,
                json=scenario.payload(),
                headers={
                    "Authorization": f"Bearer {scenario.token(tenant_id=str(uuid4()))}"
                },
            )
            assert wrong_tenant.status_code == 403

            headers = {"Authorization": f"Bearer {scenario.token()}"}
            bad_range = await client.post(
                url, json=scenario.payload(ranges=[[50, 10]]), headers=headers
            )
            assert bad_range.status_code == 400

            bad_version = await client.post(
                url,
                json=scenario.payload(algorithm_version="nope-v99"),
                headers=headers,
            )
            assert bad_version.status_code == 400

            conflicting = await client.post(
                url,
                json=scenario.payload(dry_run=True, activate=True),
                headers=headers,
            )
            assert conflicting.status_code == 400

            archive_before = len(await scenario.archive.list_records(scenario.session_id))
            dry = await client.post(
                url, json=scenario.payload(dry_run=True), headers=headers
            )
            assert dry.status_code == 200
            dry_body = dry.json()
            assert dry_body["dry_run"] is True
            assert dry_body["count"] == 1
            item = dry_body["results"][0]
            assert item["dry_run"] is True
            assert item["inserted"] is False
            assert item["activated"] is False
            projection_id = item["projection_id"]
            assert await scenario.target_repo.get_projection(UUID(projection_id)) is None
            assert await scenario.target_repo.get_active(scenario.thread_id) is None

            first = await client.post(url, json=scenario.payload(), headers=headers)
            assert first.status_code == 200
            body1 = first.json()
            assert body1["dry_run"] is False
            assert body1["results"][0]["projection_id"] == projection_id
            assert body1["results"][0]["inserted"] is True
            assert body1["results"][0]["activated"] is False

            second = await client.post(url, json=scenario.payload(), headers=headers)
            assert second.status_code == 200
            assert second.json()["results"][0]["inserted"] is False
            assert second.json()["results"][0]["projection_id"] == projection_id
            assert await scenario.target_repo.get_active(scenario.thread_id) is None

            activated = await client.post(
                url, json=scenario.payload(activate=True), headers=headers
            )
            assert activated.status_code == 200
            assert activated.json()["results"][0]["activated"] is True
            active = await scenario.target_repo.get_active(scenario.thread_id)
            assert active is not None and str(active.projection_id) == projection_id
            assert len(await scenario.archive.list_records(scenario.session_id)) == archive_before

            # Empty ranges discover covered windows from context.compacted audits.
            discovered = await client.post(
                url, json=scenario.payload(ranges=[]), headers=headers
            )
            assert discovered.status_code == 200
            assert discovered.json()["count"] >= 1

        unready = scenario.make_runtime(with_rebuilder=False)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=unready.app), base_url="http://runtime"
        ) as client:
            response = await client.post(
                url,
                json=scenario.payload(),
                headers={"Authorization": f"Bearer {scenario.token()}"},
            )
            assert response.status_code == 503


class TestProjectionTaskConfig:
    def test_migrate_and_backfill_env_parsing(self) -> None:
        migrate = ProjectionTaskConfig.from_env("migrate", {})
        assert migrate.target_version is None
        assert migrate.rollback_target is None

        rollback = ProjectionTaskConfig.from_env("rollback", {"ROLLBACK_TARGET": "0"})
        assert rollback.rollback_target == 0

        session_id = uuid4()
        backfill = ProjectionTaskConfig.from_env(
            "backfill",
            {
                "SESSION_ID": str(session_id),
                "RANGES": "3:9, 12:20",
                "DRY_RUN": "true",
            },
        )
        assert backfill.session_id == session_id
        assert backfill.thread_id == str(session_id)
        assert backfill.ranges == ((3, 9), (12, 20))
        assert backfill.dry_run is True
        assert backfill.activate is False

        with pytest.raises(ValueError):
            ProjectionTaskConfig.from_env("backfill", {})
        with pytest.raises(ValueError):
            ProjectionTaskConfig.from_env("unknown-command", {})

    def test_root_makefile_exposes_projection_tasks(self) -> None:
        result = subprocess.run(
            ["make", "help"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "migrate-projections" in result.stdout
        assert "backfill-projections" in result.stdout

    def test_cli_module_importable_without_running_main(self) -> None:
        result = subprocess.run(
            [sys.executable, "-c", "import runtime.app.projection_tasks"],
            cwd=ROOT / "services" / "agent-runtime",
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.returncode == 0
