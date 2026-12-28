from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from adapter.db.session.models import Artifact, Session, ToolCall
from django.db import connections
from presentation_test_support import StaticSourceToolResultReader
from psycopg_pool import AsyncConnectionPool
from runtime.app.authoritative_records import PostgresAuthoritativeRecordQuery
from runtime.app.config import Settings
from runtime.app.interface_library import InterfaceLibrary
from runtime.app.presentation.data_refs import DataReferences, FreeViewDataReferenceExtractor
from runtime.app.presentation.model import (
    DataReference,
    PresentationContext,
    PresentationOutcome,
    PresentationRuleContext,
)
from runtime.app.presentation.rules import (
    AuthoritativeDataRule,
    FreeViewInlineDataRule,
    MessageSurfaceRule,
)
from runtime.app.presentation_runtime import PresentationGateFactory
from sextans.contracts import (
    INTERFACE_KIND,
    INTERFACE_LIBRARY,
    INTERFACE_LIBRARY_VERSION,
    INTERFACE_SCHEMA_VERSION,
    InterfaceDescriptor,
    PresentationDecision,
    SSEEventType,
)
from test_generative_interface import (
    PresentationGraphHarness,
    RecordingClassifier,
    interface_descriptor,
)


class ProgramFixtures:
    def descriptor(self, program: str) -> dict[str, Any]:
        return {
            "schema_version": INTERFACE_SCHEMA_VERSION,
            "kind": INTERFACE_KIND,
            "library": INTERFACE_LIBRARY,
            "library_version": INTERFACE_LIBRARY_VERSION,
            "program": program,
            "source_tool_call_ids": ["call-1"],
        }

    def descriptor_model(self, program: str) -> InterfaceDescriptor:
        return InterfaceDescriptor.model_validate(self.descriptor(program))

    def free_view(self, html: str, data_ref: str = '"query_record:call-1"') -> str:
        return f"root = Col([view])\nview = HtmlView({json.dumps(html)}, {data_ref})"

    def rule_context(
        self, presentation: PresentationContext | None = None
    ) -> PresentationRuleContext:
        return PresentationRuleContext(
            spec=InterfaceLibrary.default(),
            presentation=presentation
            or PresentationContext(tenant_id="t1", user_id="u1", session_id="s1"),
        )

    async def first_violation(self, descriptor: InterfaceDescriptor) -> PresentationOutcome | None:
        gate = PresentationGateFactory.default().build()
        _, outcome = await gate.evaluate(
            {"descriptor": descriptor.model_dump(mode="json")}, self.rule_context().presentation
        )
        return outcome


class TestDataReferenceFormat:
    @pytest.mark.parametrize(
        ("text", "kind", "record_id"),
        [
            ("query_record:call-1", "query_record", "call-1"),
            (
                "artifact:0190f000-0000-7000-8000-000000000001",
                "artifact",
                "0190f000-0000-7000-8000-000000000001",
            ),
            ("hot_note:s1", "hot_note", "s1"),
            ("team_board:s1", "team_board", "s1"),
            ("memory_index:s1", "memory_index", "s1"),
            ("activity_timeline:s1", "activity_timeline", "s1"),
            ("review_record:s1", "review_record", "s1"),
            ("validation_report:s1", "validation_report", "s1"),
            ("query_record:call-with_colon:part", "query_record", "call-with_colon:part"),
        ],
    )
    def test_accepts_supported_kinds_and_ids(self, text: str, kind: str, record_id: str) -> None:
        reference = DataReferences().parse(text)
        assert reference is not None
        assert reference.kind == kind
        assert reference.record_id == record_id
        assert reference.canonical == text

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "query_record",
            "query_record:",
            ":call-1",
            "unknown:x",
            "query_record: call-1",
            "query_record:call 1",
            "query_record:call\n1",
            "query_record:" + "a" * 241,
            "x" * 257,
            "Query_Record:q1",
        ],
    )
    def test_rejects_malformed_references(self, text: str) -> None:
        assert DataReferences().parse(text) is None


class TestFreeViewDataReferenceExtractor:
    def extractor(self) -> FreeViewDataReferenceExtractor:
        return FreeViewDataReferenceExtractor(InterfaceLibrary.default())

    def test_extracts_literal_string_reference(self) -> None:
        program = 'root = Col([view])\nview = HtmlView("<p>x</p>", "query_record:call-1")'
        references = self.extractor().extract(ProgramFixtures().descriptor_model(program))
        assert [(ref.kind, ref.record_id) for ref in references] == [("query_record", "call-1")]

    def test_extracts_reference_array_in_order(self) -> None:
        program = (
            "root = Col([view])\n"
            'view = HtmlView("<p>x</p>", ["query_record:call-1", "artifact:art-1"])'
        )
        references = self.extractor().extract(ProgramFixtures().descriptor_model(program))
        assert [ref.canonical for ref in references] == [
            "query_record:call-1",
            "artifact:art-1",
        ]

    def test_extracts_escaped_html_without_losing_references(self) -> None:
        program = (
            "root = Col([view])\n"
            'view = HtmlView("<script>var x = \\"HtmlView(a, b)\\";</script>", '
            '"query_record:call-1", 240, "视图")'
        )
        references = self.extractor().extract(ProgramFixtures().descriptor_model(program))
        assert [(ref.kind, ref.record_id) for ref in references] == [("query_record", "call-1")]

    def test_collects_references_from_multiple_free_views(self) -> None:
        program = (
            "root = Col([first, second])\n"
            'first = HtmlView("<p>a</p>", "query_record:call-1")\n'
            'second = HtmlView("<p>b</p>", "artifact:art-1")'
        )
        references = self.extractor().extract(ProgramFixtures().descriptor_model(program))
        assert [ref.canonical for ref in references] == [
            "query_record:call-1",
            "artifact:art-1",
        ]

    @pytest.mark.parametrize(
        "program",
        [
            'root = Col([view])\nview = HtmlView("<p>x</p>")',
            'root = Col([view])\nview = HtmlView("<p>x</p>", "")',
            'root = Col([view])\nview = HtmlView("<p>x</p>", [])',
            'root = Col([view])\nview = HtmlView("<p>x</p>", refVar)',
            'root = Col([view])\nview = HtmlView("<p>x</p>", ["query_record:call-1", refVar])',
            'root = Col([view])\nview = HtmlView("<p>x</p>", "not-a-reference")',
            'root = Col([view])\nview = HtmlView("<p>x</p>", "unknown_kind:x")',
            'root = Col([view])\nview = HtmlView("<p>x</p>", ["query_record:call-1", 42])',
        ],
    )
    def test_unverifiable_or_malformed_references_yield_invalid_marker(self, program: str) -> None:
        references = self.extractor().extract(ProgramFixtures().descriptor_model(program))
        assert references, "an invalid reference marker must be reported"
        assert any(not ref.is_valid for ref in references)

    def test_controlled_program_without_free_view_has_no_references(self) -> None:
        program = 'root = Col([Text("查询结果")])'
        assert self.extractor().extract(ProgramFixtures().descriptor_model(program)) == ()


class FakeRecordQuery:
    def __init__(self, known: set[str]) -> None:
        self._known = known
        self.calls: list[tuple[DataReference, PresentationContext]] = []

    async def exists(self, reference: DataReference, context: PresentationContext) -> bool:
        self.calls.append((reference, context))
        return reference.canonical in self._known


class TestAuthoritativeDataRuleWithExtractor:
    def context(self) -> PresentationContext:
        return PresentationContext(tenant_id="t1", user_id="u1", session_id="s1")

    async def review(self, program: str, known: set[str]) -> Any:
        gate = PresentationGateFactory.default().build(
            data_rule=AuthoritativeDataRule(
                FreeViewDataReferenceExtractor(InterfaceLibrary.default()),
                FakeRecordQuery(known),
            ),
            source_reader=StaticSourceToolResultReader(),
        )
        _descriptor, outcome = await gate.review(
            {"descriptor": ProgramFixtures().descriptor(program)}, self.context()
        )
        return outcome

    async def test_existing_query_record_allows_free_view(self) -> None:
        program = (
            'root = Col([view])\nview = HtmlView("<div id=\'out\'></div>", "query_record:call-1")'
        )
        outcome = await self.review(program, {"query_record:call-1"})
        assert outcome.decision is PresentationDecision.ALLOW

    async def test_missing_record_denies_with_business_reason(self) -> None:
        program = 'root = Col([view])\nview = HtmlView("<div></div>", "artifact:missing")'
        outcome = await self.review(program, set())
        assert outcome.decision is PresentationDecision.DENY
        assert outcome.rule == "authoritative_data"
        assert outcome.code == "AUTHORITATIVE_DATA_NOT_FOUND"
        assert outcome.reason == "界面引用的数据不存在于当前研发任务"
        assert "artifact" not in outcome.reason

    async def test_malformed_reference_denies(self) -> None:
        program = 'root = Col([view])\nview = HtmlView("<div></div>", "bogus")'
        outcome = await self.review(program, set())
        assert outcome.decision is PresentationDecision.DENY
        assert outcome.code == "INVALID_DATA_REFERENCE"
        assert outcome.reason == "界面引用的数据格式无效"

    async def test_non_literal_reference_denies(self) -> None:
        program = (
            'root = Col([view])\nview = HtmlView("<div></div>", ["query_record:call-1", refVar])'
        )
        outcome = await self.review(program, {"query_record:call-1"})
        assert outcome.decision is PresentationDecision.DENY
        assert outcome.code == "INVALID_DATA_REFERENCE"

    async def test_all_referenced_records_are_checked(self) -> None:
        program = (
            "root = Col([view])\n"
            'view = HtmlView("<div></div>", ["query_record:call-1", "artifact:art-1"])'
        )
        outcome = await self.review(program, {"query_record:call-1"})
        assert outcome.decision is PresentationDecision.DENY
        assert outcome.code == "AUTHORITATIVE_DATA_NOT_FOUND"


THREE_D_CONFORMER_HTML = (
    "<div id='viewer' style='width:100%;height:320px'></div>"
    "<p id='status'>正在读取构象数据…</p>"
    "<script src='https://unpkg.com/3dmol@2.4.2/build/3Dmol-min.js'></script>"
    "<script>var data=window.__SEXTANS_DATA__||{records:[]};var record=data.records[0];"
    "var output=record&&record.data?record.data.output:null;"
    "var item=output&&output.results?output.results[0]:null;var conformer=item&&item.conformer;"
    "var statusNode=document.getElementById('status');"
    "if(!conformer||!conformer.atoms||!conformer.atoms.length){"
    "statusNode.textContent=(item&&item.conformer_error?item.conformer_error.message:'')"
    "||'该分子暂无可用的权威构象数据';"
    "}else{statusNode.textContent=item.molecular_formula+'：'+conformer.atoms.length"
    "+' 个原子，'+conformer.bonds.length+' 个键（权威构象，种子 '+conformer.seed+'）';"
    "if(typeof $3Dmol!=='undefined'){"
    "var atoms=conformer.atoms.map(function(a){return {elem:a.element,x:a.x,y:a.y,z:a.z};});"
    "var bonds=conformer.bonds.map(function(b){return {a:b.a,b:b.b,order:b.order};});"
    "var viewer=$3Dmol.createViewer('viewer',{backgroundColor:'white'});"
    "viewer.addModel(JSON.stringify({atoms:atoms,bonds:bonds}),'json');"
    "viewer.setStyle({stick:{radius:0.14}});viewer.zoomTo();viewer.render();}}</script>"
)

THREE_MODULE_CONFORMER_HTML = (
    "<div id='scene'></div><script type='module'>"
    "import * as THREE from 'https://unpkg.com/three@0.160.0/build/three.module.js';"
    "var data=window.__SEXTANS_DATA__;"
    "var conformer=data.records[0].data.output.results[0].conformer;"
    "var scene=new THREE.Scene();"
    "var atomGeometry=new THREE.SphereGeometry(0.25,16,12);"
    "var material=new THREE.MeshStandardMaterial({color:0x8899aa});"
    "var camera=new THREE.PerspectiveCamera(45,1,0.1,100);"
    "camera.position.set(0,0,12);"
    "conformer.atoms.forEach(function(atom){"
    "var mesh=new THREE.Mesh(atomGeometry,material);"
    "mesh.position.set(atom.x,atom.y,atom.z);scene.add(mesh);});</script>"
)

COORDINATES_MESSAGE = "自由视图不得内联分子坐标，3D 分子视图必须读取查询记录中的权威构象数据"
ATOM_LITERAL_MESSAGE = "自由视图不得自行拼凑分子几何，3D 分子视图必须读取查询记录中的权威构象数据"
SMILES_MESSAGE = "自由视图不得内联分子结构文本，只能读取宿主注入的权威记录"
SMILES_GEOMETRY_MESSAGE = (
    "自由视图不得由结构文本在页面内生成分子几何，3D 分子视图必须读取查询记录中的权威构象数据"
)
INLINE_MESSAGE = "自由视图不得内联任务数据，只能读取宿主注入的权威记录"
SCIENTIFIC_MESSAGE = "自由视图不得内联科学数值，只能读取宿主注入的权威记录"


DETAIL_SURFACES = (
    "hot_note",
    "memory_index",
    "activity_timeline",
    "team_board",
    "review_detail",
    "validation_detail",
)


class TestMessageSurfaceRule:
    def context(self, session_id: str = "s1") -> PresentationContext:
        return PresentationContext(tenant_id="t1", user_id="u1", session_id=session_id)

    def descriptor(self, program: str, surface: str) -> InterfaceDescriptor:
        return InterfaceDescriptor.model_validate(
            {**ProgramFixtures().descriptor(program), "surface": surface}
        )

    def free_view(self, ref: str) -> str:
        return f'root = Col([view])\nview = HtmlView("<div id=\'out\'></div>", "{ref}")'

    def rule(self) -> MessageSurfaceRule:
        return MessageSurfaceRule()

    def rule_context(self) -> PresentationRuleContext:
        return PresentationRuleContext(spec=InterfaceLibrary.default(), presentation=self.context())

    @pytest.mark.parametrize("surface", DETAIL_SURFACES)
    async def test_detail_surface_is_denied_even_when_data_ref_matches_task(
        self, surface: str
    ) -> None:
        rule = self.rule()
        program = self.free_view("hot_note:s1")
        descriptor = self.descriptor(program, surface)
        violation = await rule.check(descriptor, self.rule_context())
        assert violation is not None
        assert violation.rule == "interface_surface"
        assert violation.code == "INTERFACE_SURFACE_FORBIDDEN"
        assert violation.decision is PresentationDecision.DENY

    async def test_message_surface_is_allowed(self) -> None:
        rule = self.rule()
        message = self.descriptor('root = Col([Text("说明")])', "message")
        assert await rule.check(message, self.rule_context()) is None

    @pytest.mark.parametrize("surface", DETAIL_SURFACES)
    async def test_gate_and_recheck_reject_detail_surface_before_classifier(
        self, surface: str
    ) -> None:
        classifier = RecordingClassifier(
            PresentationOutcome(decision=PresentationDecision.ALLOW, reason="放行")
        )
        gate = PresentationGateFactory.default().build(
            classifier=classifier,
            data_rule=AuthoritativeDataRule(
                FreeViewDataReferenceExtractor(InterfaceLibrary.default()),
                FakeRecordQuery({"hot_note:s1", "team_board:s1"}),
            ),
            source_reader=StaticSourceToolResultReader(),
        )
        for ref in ("hot_note:s1", "team_board:s1"):
            args = {
                "descriptor": {
                    **ProgramFixtures().descriptor(self.free_view(ref)),
                    "surface": surface,
                }
            }
            _descriptor, outcome = await gate.review(args, self.context())
            assert outcome.decision is PresentationDecision.DENY
            assert outcome.rule == "interface_surface"
            assert outcome.code == "INTERFACE_SURFACE_FORBIDDEN"
            assert outcome.reason
            for forbidden in ("surface", "dataRef", "classifier", "HtmlView", "hot_note"):
                assert forbidden.lower() not in outcome.reason.lower()
            assert classifier.calls == []

            _d, recheck_outcome = await gate.recheck(args, self.context())
            assert recheck_outcome is not None
            assert recheck_outcome.decision is PresentationDecision.DENY
            assert recheck_outcome.code == "INTERFACE_SURFACE_FORBIDDEN"

    async def test_non_message_surface_denied_even_without_source_annotation(self) -> None:
        gate = PresentationGateFactory.default().build(
            classifier=RecordingClassifier(
                PresentationOutcome(decision=PresentationDecision.ALLOW, reason="放行")
            ),
            source_reader=StaticSourceToolResultReader(),
        )
        payload = ProgramFixtures().descriptor('root = Col([Text("热点")])')
        payload.pop("source_tool_call_ids")
        payload["surface"] = "hot_note"
        _descriptor, outcome = await gate.review({"descriptor": payload}, self.context())
        assert outcome.decision is PresentationDecision.DENY
        assert outcome.rule == "interface_surface"
        assert outcome.code == "INTERFACE_SURFACE_FORBIDDEN"


class TestInlineFreeViewDataRule:
    @pytest.mark.parametrize(
        ("html", "message"),
        [
            (
                "<script>var c=[[1.234,2.345,3.456],[4.567,5.678,6.789]];</script>",
                COORDINATES_MESSAGE,
            ),
            ("<script>var a=[0.1234,0.5678,0.9012];</script>", COORDINATES_MESSAGE),
            ("<script>var pts=[1.2345,2.3456,3.4567];</script>", COORDINATES_MESSAGE),
            (
                '<script>var mol="C 0.1234 1.2345 -2.3456 O 1.4000 0.0000 0.0000";</script>',
                COORDINATES_MESSAGE,
            ),
            (
                '<script>var atoms=[["C",0,0,0],["O",1,0,0]];</script>',
                ATOM_LITERAL_MESSAGE,
            ),
            (
                "<script>var p=new Float32Array([0,0,0,1.4,0,0.5,0,1,0]);</script>",
                ATOM_LITERAL_MESSAGE,
            ),
            (
                '<script>var a={elem:"C",x:0,y:0,z:0};</script>',
                ATOM_LITERAL_MESSAGE,
            ),
            (
                "<script>var s=window.__SEXTANS_DATA__.records[0].data.output.results[0].smiles;"
                'var v=$3Dmol.createViewer("viewer");v.addModel(s,"smi");</script>',
                SMILES_GEOMETRY_MESSAGE,
            ),
            (
                "<script>var s=window.__SEXTANS_DATA__.records[0].data.output.results[0].smiles;"
                "var m=RDKit.MolFromSmiles(s);</script>",
                SMILES_GEOMETRY_MESSAGE,
            ),
            ('<script>var smiles = "c1ccccc1";</script>', SMILES_MESSAGE),
            ("<script>var smiles = 'CC(=O)O';</script>", SMILES_MESSAGE),
            ('<div data-smiles="C1=CC=CC=C1"></div>', SMILES_MESSAGE),
            ("<p>CC(=O)O</p>", SMILES_MESSAGE),
            (
                '<script>var rows = [["A", 1.5], ["B", 2.5], ["C", 3.5]];</script>',
                INLINE_MESSAGE,
            ),
            (
                "<script>var rows = [{name: 'A', value: 1.5}, {name: 'B', value: 2.5}];</script>",
                INLINE_MESSAGE,
            ),
            ("<table><tr><td>-6.812</td></tr></table>", SCIENTIFIC_MESSAGE),
        ],
    )
    async def test_flags_inline_task_data_with_business_reason(
        self, html: str, message: str
    ) -> None:
        program = ProgramFixtures().free_view(html)
        violation = await FreeViewInlineDataRule().check(
            ProgramFixtures().descriptor_model(program),
            ProgramFixtures().rule_context(),
        )
        assert violation is not None
        assert violation.rule == "interface_free_view"
        assert violation.code == "FREE_VIEW_INLINE_DATA"
        assert violation.message == message

    @pytest.mark.parametrize(
        "html",
        [
            (
                "<div id='out'>加载中</div><script>var d=window.__SEXTANS_DATA__;"
                "document.getElementById('out').textContent=d.records[0].data.output.items[0].name;"
                "</script>"
            ),
            (
                "<style>body{margin:0;padding:8px;background:rgba(0,0,0,.5);"
                "font-family:sans-serif}</style><div class='card'>说明</div>"
            ),
            (
                "<script>var colors=['#fff','#000'];function draw(){var s=3;"
                "for(var i=0;i<s;i++){document.body.appendChild(document.createElement('div'));}}"
                "</script>"
            ),
            "<svg viewBox='0 0 100.5 50.25'><path d='M 10.5 20.5 L 30.25 40.75'/></svg>",
            "<script>var width=640,height=360;var opts={margin:12,padding:8};</script>",
            "<div class='toolbar'><button type='button'>继续提问</button></div>",
            THREE_D_CONFORMER_HTML,
            THREE_MODULE_CONFORMER_HTML,
        ],
    )
    async def test_allows_rendering_scripts_and_styles(self, html: str) -> None:
        program = ProgramFixtures().free_view(html)
        violation = await FreeViewInlineDataRule().check(
            ProgramFixtures().descriptor_model(program),
            ProgramFixtures().rule_context(),
        )
        assert violation is None

    async def test_3d_conformer_free_view_passes_deterministic_rules_and_keeps_data_ref(
        self,
    ) -> None:
        program = ProgramFixtures().free_view(THREE_D_CONFORMER_HTML)
        descriptor = ProgramFixtures().descriptor_model(program)
        violation = await ProgramFixtures().first_violation(descriptor)
        assert violation is None
        references = FreeViewDataReferenceExtractor(InterfaceLibrary.default()).extract(descriptor)
        assert [(ref.kind, ref.record_id) for ref in references] == [("query_record", "call-1")]

    async def test_rule_is_part_of_default_deterministic_rules(self) -> None:
        program = ProgramFixtures().free_view('<script>var s="CCO";</script>')
        violation = await ProgramFixtures().first_violation(
            ProgramFixtures().descriptor_model(program)
        )
        assert violation is not None
        assert violation.code == "FREE_VIEW_INLINE_DATA"

    async def test_escaped_script_strings_are_detected(self) -> None:
        html = '<script>var smiles = "C1=CC=CC=C1";</script>'
        program = ProgramFixtures().free_view(html, '"artifact:a1"')
        violation = await FreeViewInlineDataRule().check(
            ProgramFixtures().descriptor_model(program),
            ProgramFixtures().rule_context(),
        )
        assert violation is not None
        assert violation.code == "FREE_VIEW_INLINE_DATA"


class ResearchTaskDatabase:
    """Seeds control-plane rows for one research task in the session test schema."""

    def __init__(
        self, tenant_id: Any, session_id: Any, user_id: Any, tool_call_id: str = "call-1"
    ) -> None:
        self.tool_call_id = tool_call_id
        self.tenant_id = tenant_id
        self.session_id = session_id
        self.user_id = user_id
        now = datetime(2026, 1, 1, tzinfo=UTC)
        self._session = Session.objects.using("session").create(
            id=session_id,
            tenant_id=tenant_id,
            user_id=user_id,
            kind="research_task",
            status="active",
            title="权威数据测试",
            created_at=now,
            updated_at=now,
        )
        self._tool_call = ToolCall.objects.using("session").create(
            tenant_id=tenant_id,
            session_id=session_id,
            tool_call_id=tool_call_id,
            mcp_server="compound",
            tool_name="search_compounds",
            input={"query": "乙烯酯"},
            output={"ok": True, "items": [{"name": "碳酸乙烯酯"}]},
            status="success",
            review_result="allow",
            review_reason="常规查询",
            created_at=now,
        )
        ToolCall.objects.using("session").create(
            tenant_id=tenant_id,
            session_id=session_id,
            tool_call_id=f"{tool_call_id}-failed",
            mcp_server="compound",
            tool_name="search_compounds",
            input={},
            output={"ok": False},
            status="error",
            created_at=now,
        )
        self.artifact_id = uuid.uuid4()
        self._artifact = Artifact.objects.using("session").create(
            id=self.artifact_id,
            tenant_id=tenant_id,
            session_id=session_id,
            artifact_type="molecule_candidates",
            title="候选分子",
            summary="已排序",
            payload={"candidates": []},
            status="pending_review",
            validation_state="verified",
            validation_report={"status": "passed", "scope": {"covered": ["valence"]}},
            created_at=now,
        )
        self._insert_hot_note(now)
        self._insert_memory_index(now)

    def _insert_memory_index(self, now: Any) -> None:
        with connections["session"].cursor() as cursor:
            cursor.execute(
                "INSERT INTO mcp_memory.memory_index_revision "
                "(index_id, tenant_id, session_id, version, idempotency_key, reason, summary, "
                "tags, record_refs, content_sha256, user_id, actor_id, actor_kind, actor_role, "
                "created_at) VALUES (%s, %s, %s, 1, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, "
                "%s, %s, %s, %s)",
                [
                    uuid.uuid4(),
                    self.tenant_id,
                    self.session_id,
                    f"key-{self.session_id}",
                    "保存确定性核验",
                    "主助手摘要",
                    '["validation"]',
                    "[]",
                    "b" * 64,
                    self.user_id,
                    "main",
                    "main_assistant",
                    "member",
                    now,
                ],
            )

    def _insert_hot_note(self, now: Any) -> None:
        revision_id = uuid.uuid4()
        with connections["session"].cursor() as cursor:
            cursor.execute(
                "INSERT INTO mcp_memory.hot_note_revision "
                "(revision_id, tenant_id, session_id, version, content, content_sha256, "
                "previous_sha256, author_id, created_at) "
                "VALUES (%s, %s, %s, 1, %s, %s, NULL, %s, %s)",
                [
                    revision_id,
                    self.tenant_id,
                    self.session_id,
                    '{"goal": "验证低温配方"}',
                    "a" * 64,
                    self.user_id,
                    now,
                ],
            )
            cursor.execute(
                "INSERT INTO mcp_memory.hot_note_current "
                "(tenant_id, session_id, revision_id, version, content, content_sha256, "
                "previous_sha256, author_id, created_at) "
                "VALUES (%s, %s, %s, 1, %s, %s, NULL, %s, %s)",
                [
                    self.tenant_id,
                    self.session_id,
                    revision_id,
                    '{"goal": "验证低温配方"}',
                    "a" * 64,
                    self.user_id,
                    now,
                ],
            )

    def cleanup(self) -> None:
        with connections["session"].cursor() as cursor:
            cursor.execute(
                "TRUNCATE mcp_memory.hot_note_current, mcp_memory.hot_note_revision, "
                "mcp_memory.memory_index_revision CASCADE"
            )
        Artifact.objects.using("session").filter(id=self.artifact_id).delete()
        ToolCall.objects.using("session").filter(session_id=self.session_id).delete()
        Session.objects.using("session").filter(id=self.session_id).delete()


class TestPostgresAuthoritativeRecordQuery:
    def _exercise(
        self,
        conninfo: str,
        seed: dict[str, Any],
    ) -> None:
        asyncio.run(self._run(conninfo, seed))

    async def _run(self, conninfo: str, seed: dict[str, Any]) -> None:
        pool = AsyncConnectionPool(conninfo, open=False)
        await pool.open()
        try:
            query = PostgresAuthoritativeRecordQuery(pool)
            tenant_id = seed["tenant_id"]
            session_id = seed["session_id"]
            user_id = seed["user_id"]
            own_artifact = seed["own_artifact"]
            other = seed["other"]
            own = seed["own"]
            context = PresentationContext(
                tenant_id=str(tenant_id), user_id=str(user_id), session_id=str(session_id)
            )

            async def exists(reference: str, ctx: PresentationContext = context) -> bool:
                parsed = DataReferences().parse(reference)
                assert parsed is not None
                return await query.exists(parsed, ctx)

            assert await exists("query_record:call-1") is True
            assert await exists(f"query_record:{own['tool_call_id']}-failed") is False
            assert await exists(f"artifact:{own_artifact}") is True
            assert await exists(f"hot_note:{session_id}") is True
            assert await exists(f"team_board:{session_id}") is True
            assert await exists(f"memory_index:{session_id}") is True
            assert await exists(f"activity_timeline:{session_id}") is True
            assert await exists(f"review_record:{session_id}") is True
            assert await exists(f"validation_report:{session_id}") is True

            assert await exists("query_record:missing") is False
            assert await exists(f"artifact:{other['artifact_id']}") is False
            assert await exists(f"artifact:{seed['foreign']['artifact_id']}") is False
            assert await exists(f"hot_note:{other['session_id']}") is False
            assert await exists("hot_note:not-a-uuid") is False
            assert await exists("team_board:missing") is False
            assert await exists(f"memory_index:{other['session_id']}") is False
            assert await exists("memory_index:not-a-uuid") is False
            assert await exists("activity_timeline:missing") is False
            assert await exists("review_record:missing") is False
            assert await exists("validation_report:missing") is False

            other_context = PresentationContext(
                tenant_id=str(tenant_id),
                user_id=str(user_id),
                session_id=str(other["session_id"]),
            )
            assert await exists(f"artifact:{other['artifact_id']}", other_context) is True
            assert await exists(f"artifact:{own_artifact}", other_context) is False
            assert await exists(f"query_record:{own['tool_call_id']}", other_context) is False
            assert await exists(f"query_record:{other['tool_call_id']}", other_context) is True
            assert await exists(f"memory_index:{other['session_id']}", other_context) is True
            assert await exists(f"memory_index:{session_id}", other_context) is False
            assert await exists(f"activity_timeline:{other['session_id']}", other_context) is True
            assert await exists(f"activity_timeline:{session_id}", other_context) is False
            assert await exists(f"review_record:{other['session_id']}", other_context) is True
            assert await exists(f"review_record:{session_id}", other_context) is False
            assert await exists(f"validation_report:{other['session_id']}", other_context) is True
            assert await exists(f"validation_report:{session_id}", other_context) is False

            cross_tenant = PresentationContext(
                tenant_id=str(uuid.uuid4()), user_id=str(user_id), session_id=str(session_id)
            )
            assert await exists("query_record:call-1", cross_tenant) is False
            assert await exists(f"artifact:{own_artifact}", cross_tenant) is False
            assert await exists(f"hot_note:{session_id}", cross_tenant) is False
            assert await exists(f"team_board:{session_id}", cross_tenant) is False
            assert await exists(f"memory_index:{session_id}", cross_tenant) is False
            assert await exists(f"activity_timeline:{session_id}", cross_tenant) is False
            assert await exists(f"review_record:{session_id}", cross_tenant) is False
            assert await exists(f"validation_report:{session_id}", cross_tenant) is False

            invalid_context = PresentationContext(
                tenant_id="not-a-uuid", user_id=str(user_id), session_id=str(session_id)
            )
            assert await exists("query_record:call-1", invalid_context) is False
            assert own["session_id"] == session_id
        finally:
            await pool.close()

    def test_resolves_task_scoped_records_and_rejects_foreign_ones(self) -> None:
        tenant_id = uuid.uuid4()
        user_id = uuid.uuid4()
        session_id = uuid.uuid4()
        own = ResearchTaskDatabase(tenant_id, session_id, user_id)
        other = ResearchTaskDatabase(tenant_id, uuid.uuid4(), user_id, tool_call_id="call-2")
        foreign = ResearchTaskDatabase(uuid.uuid4(), uuid.uuid4(), user_id)
        settings = Settings.from_env()
        conninfo = Settings(
            database_url=settings.database_url.replace(
                "/sextans", "/" + os.environ["POSTGRES_TEST_DB"]
            ),
            redis_url="redis://localhost",
            internal_jwt_secret="test",
            llm=settings.llm,
        ).conninfo("session")
        try:
            self._exercise(
                conninfo,
                {
                    "tenant_id": tenant_id,
                    "session_id": session_id,
                    "user_id": user_id,
                    "own_artifact": own.artifact_id,
                    "own": {"session_id": own.session_id, "tool_call_id": own.tool_call_id},
                    "other": {
                        "session_id": other.session_id,
                        "artifact_id": other.artifact_id,
                        "tool_call_id": other.tool_call_id,
                    },
                    "foreign": {"artifact_id": foreign.artifact_id},
                },
            )
        finally:
            own.cleanup()
            other.cleanup()
            foreign.cleanup()


class TestPresentationGateGraphIntegration:
    async def test_free_view_with_existing_record_reaches_allow_and_emits_interface(self) -> None:

        harness = PresentationGraphHarness()
        program = (
            'root = Col([view])\nview = HtmlView("<div id=\'out\'></div>", "query_record:call-1")'
        )
        gate = PresentationGateFactory.default().build(
            classifier=RecordingClassifier(
                PresentationOutcome(decision=PresentationDecision.ALLOW, reason="放行")
            ),
            data_rule=AuthoritativeDataRule(
                FreeViewDataReferenceExtractor(InterfaceLibrary.default()),
                FakeRecordQuery({"query_record:call-1"}),
            ),
            source_reader=StaticSourceToolResultReader(),
        )
        model = harness.model_for({"descriptor": interface_descriptor(program)})
        _graph, events, orchestrator, _archive = harness.build(model, gate=gate)
        request = harness.make_request()

        await orchestrator.run(request, "run-1")

        assert events.of_type(SSEEventType.REVIEW_DECIDED)[0]["decision"] == "allow"
        generated = events.of_type(SSEEventType.INTERFACE_GENERATED)
        assert len(generated) == 1
        assert generated[0]["decision"] == "allow"

    async def test_missing_record_denies_before_classifier_with_business_reason(self) -> None:

        harness = PresentationGraphHarness()
        program = (
            'root = Col([view])\nview = HtmlView("<div id=\'out\'></div>", "artifact:missing")'
        )
        classifier = RecordingClassifier(
            PresentationOutcome(decision=PresentationDecision.ALLOW, reason="放行")
        )
        gate = PresentationGateFactory.default().build(
            classifier=classifier,
            data_rule=AuthoritativeDataRule(
                FreeViewDataReferenceExtractor(InterfaceLibrary.default()),
                FakeRecordQuery(set()),
            ),
            source_reader=StaticSourceToolResultReader(),
        )
        model = harness.model_for({"descriptor": interface_descriptor(program)})
        graph, events, orchestrator, archive = harness.build(model, gate=gate)
        request = harness.make_request()

        await orchestrator.run(request, "run-1")

        review = events.of_type(SSEEventType.REVIEW_DECIDED)[0]
        assert review["decision"] == "deny"
        assert review["rule"] == "authoritative_data"
        assert review["reason"] == "界面引用的数据不存在于当前研发任务"
        assert "artifact" not in review["reason"]
        archived_reviews = [
            record
            for record in await archive.list_records(request.session_id)
            if record.kind == "review.decided"
        ]
        assert archived_reviews[0].payload["presentation"]["code"] == (
            "AUTHORITATIVE_DATA_NOT_FOUND"
        )
        assert classifier.calls == []
        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        tool_message = next(
            message for message in snapshot.values["messages"] if message.type == "tool"
        )
        payload = json.loads(tool_message.content)
        assert payload["decision"] == "deny"
        assert payload["error"]["details"]["rule"] == "authoritative_data"
        assert payload["error"]["details"]["review_code"] == "AUTHORITATIVE_DATA_NOT_FOUND"

    async def test_inline_task_data_in_free_view_is_denied_and_never_rendered(self) -> None:

        harness = PresentationGraphHarness()
        html = "<script>var coords=[[1.234,2.345,3.456],[4.567,5.678,6.789]];</script>"
        program = f"root = Col([view])\nview = HtmlView({json.dumps(html)}, 'query_record:call-1')"
        gate = PresentationGateFactory.default().build(
            classifier=RecordingClassifier(
                PresentationOutcome(decision=PresentationDecision.ALLOW, reason="放行")
            ),
            data_rule=AuthoritativeDataRule(
                FreeViewDataReferenceExtractor(InterfaceLibrary.default()),
                FakeRecordQuery({"query_record:call-1"}),
            ),
            source_reader=StaticSourceToolResultReader(),
        )
        model = harness.model_for({"descriptor": interface_descriptor(program)})
        _graph, events, orchestrator, _archive = harness.build(model, gate=gate)
        request = harness.make_request()

        await orchestrator.run(request, "run-1")

        review = events.of_type(SSEEventType.REVIEW_DECIDED)[0]
        assert review["decision"] == "deny"
        assert review["rule"] == "interface_free_view"
        assert review["reason"] == COORDINATES_MESSAGE
        assert events.of_type(SSEEventType.INTERFACE_GENERATED) == []
