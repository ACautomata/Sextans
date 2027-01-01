from __future__ import annotations

import json
from io import BytesIO

import pytest
from jsonschema import Draft202012Validator
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables.config import var_child_runnable_config
from runtime.app.archive.capacity import ArchiveCapacityPolicy, ObjectCapacityExceeded
from runtime.app.archive.readiness import ArchiveReadinessProbe
from runtime.app.archive.storage import MinioArchiveObjectStore
from runtime.app.config import Settings
from runtime.app.demo import DemoScript
from runtime.app.llm import ScriptedToolModel
from runtime.app.skills.activation import SkillActivationTools
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry


class ListedArchiveObject:
    size = 75


class ListingMinioClient:
    def list_objects(self, bucket, prefix="", recursive=False):
        assert bucket == "runtime-archive"
        assert prefix == "raw/"
        assert recursive is True
        return [ListedArchiveObject(), ListedArchiveObject()]


class ReadinessObjectStore:
    def __init__(self):
        self.items = {}

    def put_sync(self, key, data):
        self.items[key] = data

    def get_sync(self, key):
        return self.items[key]

    def remove_sync(self, key):
        del self.items[key]

    def used_bytes(self):
        return 0


class StagingBucketClient:
    def __init__(self):
        self.stored_objects = {"raw-staging/task/id/hash.json": b"complete fact"}

    def bucket_exists(self, bucket):
        return True

    def get_object(self, bucket, key):
        response = BytesIO(self.stored_objects[key])
        response.release_conn = lambda: None
        return response

    def put_object(self, bucket, key, body, length, content_type):
        self.stored_objects[key] = body.read()

    def remove_object(self, bucket, key):
        del self.stored_objects[key]


class LeafListedObject:
    def __init__(self, name):
        self.object_name = name


class LeafListingMinioClient:
    def list_objects(self, bucket, prefix="", recursive=False):
        assert recursive is True
        return [LeafListedObject("raw-staging/tenant/task/id/hash.json")]


class TestArchiveCapacityDelivery:
    def test_explicit_archive_capacity_blocks_new_writes_without_deleting(self) -> None:
        policy = ArchiveCapacityPolicy(warning_bytes=100, fail_closed_bytes=200)
        with pytest.raises(ObjectCapacityExceeded, match="warning_bytes=100"):
            policy.before_write(100)
        with pytest.raises(ObjectCapacityExceeded, match="fail_closed_bytes=200"):
            policy.before_write(200)
        policy.before_write(99)

    def test_object_store_reports_used_bytes_without_expiry_or_removal(self) -> None:
        store = MinioArchiveObjectStore(ListingMinioClient(), "runtime-archive")
        assert store.used_bytes() == 150

    def test_capacity_settings_are_explicit_and_opt_in_fail_closed(self) -> None:
        settings = Settings.from_env(
            {
                "INTERNAL_JWT_SECRET": "test-secret",
                "ALLOW_DEV_DEFAULTS": "true",
                "ARCHIVE_WARNING_BYTES": "100",
                "ARCHIVE_FAIL_CLOSED_BYTES": "200",
            }
        )
        assert settings.archive_warning_bytes == 100
        assert settings.archive_fail_closed_bytes == 200

    @pytest.mark.asyncio
    async def test_readiness_requires_object_write_and_capacity(self) -> None:
        objects = ReadinessObjectStore()
        assert await ArchiveReadinessProbe(objects, ArchiveCapacityPolicy(100, 200)).ready()
        assert objects.items == {}
        objects.used_bytes = lambda: 100
        assert not await ArchiveReadinessProbe(objects, ArchiveCapacityPolicy(100, 200)).ready()

    def test_session_archive_connection_uses_qualified_schema(self) -> None:
        settings = Settings.from_env(
            {"INTERNAL_JWT_SECRET": "secret", "ALLOW_DEV_DEFAULTS": "true"}
        )
        assert "search_path=session" in settings.conninfo("session")

    def test_delivery_demo_binds_current_session_and_persisted_raw_reference(self) -> None:
        session = "01a2a6db-f4c9-7f68-b0e2-15d0e52c3003"
        model = ScriptedToolModel(
            turns=DemoScript.delivery_turns(), turn_builder=DemoScript.delivery_turn
        )
        messages = [HumanMessage(content="完整恢复验收", id="input-one")]
        messages[0].additional_kwargs["raw_record_id"] = "01a2a6db-f4c9-7f68-b0e2-15d0e52c3004"
        token = var_child_runnable_config.set({"configurable": {"thread_id": session}})
        calls = []
        teammate_number = 0
        board_number = 0
        for _ in range(16):
            turn = model._turn_for(messages)
            messages.append(turn)
            calls.extend(turn.tool_calls)
            if not turn.tool_calls:
                continue
            call = turn.tool_calls[0]
            payload = {"ok": True}
            if call["name"] == "create_teammate":
                teammate_number += 1
                payload = {"teammate": {"id": f"teammate-id-{teammate_number}"}}
            elif call["name"] == "get_teammate":
                number = len([item for item in calls if item["name"] == "get_teammate"])
                payload["teammate"] = {"actor_id": f"teammate:actor-{number}"}
            elif call["name"] == "create_team_task":
                board_number += 1
                payload["task"] = {"id": f"board-id-{board_number}", "record_refs": []}
            elif call["name"] == "compute_properties":
                payload["mcp_declarations"] = [
                    {
                        "type": "memory.index.suggested",
                        "suggestion_id": "01a2a6db-f4c9-7f68-b0e2-15d0e52c3010",
                        "state": "pending",
                    }
                ]
            messages.append(
                ToolMessage(
                    content=json.dumps(payload), tool_call_id=call["id"], name=call["name"]
                )
            )
        var_child_runnable_config.reset(token)
        assert [call["name"] for call in calls] == [
            "activate_skill",
            "search_compounds",
            "memory_write",
            "create_teammate",
            "create_teammate",
            "memory_write",
            "get_teammate",
            "get_teammate",
            "create_team_task",
            "create_team_task",
            "send_team_message",
            "send_team_message",
            "compute_properties",
            "memory_index_ignore",
            "get_compound",
        ]
        assert calls[2]["args"]["key"] == "goal/delivery-recovery"
        assert calls[2]["args"]["kind"] == "goal"
        assert "离线部署" in calls[2]["args"]["value"]
        assert calls[2]["args"]["refs"] == ["01a2a6db-f4c9-7f68-b0e2-15d0e52c3004"]
        assert calls[2]["args"]["pinned"] is True
        assert calls[3]["args"]["tools"] == [
            "search_compounds",
            "list_team_tasks",
            "update_team_task",
            "send_team_message",
        ]
        assert calls[5]["args"]["kind"] == "note"
        assert calls[5]["args"]["refs"] == ["01a2a6db-f4c9-7f68-b0e2-15d0e52c3004"]
        assert calls[5]["args"]["idempotency_key"] == f"issue-124:{session}:input"
        catalog = ToolCatalog.default()
        for index in (2, 5, 8, 10, 14):
            name = calls[index]["name"]
            Draft202012Validator(catalog.schema_for(name)).validate(calls[index]["args"])
        assert calls[8]["args"]["assignee_actor_id"] == "teammate:actor-1"
        assert calls[9]["args"]["assignee_actor_id"] == "teammate:actor-2"
        assert calls[10]["args"]["task_id"] == "board-id-1"
        assert calls[10]["args"]["recipient_actor_id"] == "teammate:actor-1"
        assert calls[11]["args"]["task_id"] == "board-id-2"
        assert calls[11]["args"]["recipient_actor_id"] == "teammate:actor-2"
        assert calls[12]["args"] == {
            "smiles": ["CCO"],
            "properties": ["molecular_weight", "logp"],
        }
        assert calls[13]["args"] == {"suggestion_id": "01a2a6db-f4c9-7f68-b0e2-15d0e52c3010"}
        assert calls[14]["name"] == "get_compound"
        assert calls[14]["args"] == {"compound_id": "issue-124-async-lease"}
        assert calls[14]["id"] == f"call-delivery-{session}-async-lease"
        assert all(call["id"].startswith(f"call-delivery-{session}-") for call in calls)

        board_number = 0
        for actor in ("teammate:actor-1", "teammate:actor-2"):
            token = var_child_runnable_config.set(
                {"configurable": {"thread_id": f"teammate:{actor.removeprefix('teammate:')}"}}
            )
            teammate_messages = [HumanMessage(content="完成分配给我的 board 任务")]
            first_turn = model._turn_for(teammate_messages)
            assert first_turn.tool_calls == []
            assert "等待" in first_turn.content
            teammate_messages.append(first_turn)
            teammate_messages.append(HumanMessage(content="board 任务已分配，继续"))
            teammate_calls = []
            for _ in range(3):
                turn = model._turn_for(teammate_messages)
                teammate_messages.append(turn)
                teammate_calls.extend(turn.tool_calls)
                if not turn.tool_calls:
                    continue
                call = turn.tool_calls[0]
                if call["name"] == "list_team_tasks":
                    board_number += 1
                    payload = {
                        "ok": True,
                        "tasks": [
                            {
                                "id": f"board-id-{board_number}",
                                "assignee_actor_id": actor,
                                "status": "executing",
                                "version": 2,
                            }
                        ],
                    }
                else:
                    payload = {"ok": True}
                teammate_messages.append(
                    ToolMessage(
                        content=json.dumps(payload),
                        tool_call_id=call["id"],
                        name=call["name"],
                    )
                )
            var_child_runnable_config.reset(token)
            assert [call["name"] for call in teammate_calls] == [
                "list_team_tasks",
                "update_team_task",
            ]
            assert teammate_calls[1]["args"]["expected_version"] == 2
            assert teammate_calls[1]["args"]["status"] == "completed"
            assert all(
                call["id"].startswith(f"call-delivery-{actor}-") for call in teammate_calls
            )

    @pytest.mark.asyncio
    async def test_staging_cleanup_rejects_final_and_deletes_only_staging_copy(self) -> None:
        objects = StagingBucketClient()
        store = MinioArchiveObjectStore(objects, "runtime-archive")
        await store.discard_staging("raw-staging/task/id/hash.json")
        assert objects.stored_objects == {}
        objects.stored_objects["raw/task/id/hash.json"] = b"permanent fact"
        with pytest.raises(Exception, match="non-staging"):
            await store.discard_staging("raw/task/id/hash.json")
        assert objects.stored_objects == {"raw/task/id/hash.json": b"permanent fact"}

    @pytest.mark.asyncio
    async def test_reconciliation_lists_leaf_objects_not_minio_directory_markers(self) -> None:
        store = MinioArchiveObjectStore(LeafListingMinioClient(), "runtime-archive")
        assert await store.list_keys("raw-staging/tenant/task/") == [
            "raw-staging/tenant/task/id/hash.json"
        ]

    def test_dynamic_skill_tools_can_be_delegated_without_overriding_explicit_whitelist(
        self,
    ) -> None:
        tools = SkillActivationTools(SkillRegistry.default())
        available = tools.available_for_delegation(
            ["molecule_screening"], ["create_teammate", "get_teammate"], None
        )
        assert "search_compounds" in available
        assert "create_teammate" in available
        assert (
            tools.available_for_delegation(
                ["molecule_screening"], ["search_compounds"], ["search_compounds"]
            )
            == ["search_compounds"]
        )

    def test_delivery_demo_team_update_wake_does_not_repeat_final_acceptance_reply(self) -> None:
        messages = [
            AIMessage(content=""),
            AIMessage(
                content="issue-124 离线部署、多协作者 board、协作记忆与原始档案验收数据已写入。"
            ),
            HumanMessage(content='团队任务状态更新：{"id":"board-1","status":"completed"}'),
        ]
        reply = DemoScript.delivery_turn(messages, 16, "session-1")
        assert (
            reply.content
            != "issue-124 离线部署、多协作者 board、协作记忆与原始档案验收数据已写入。"
        )
        assert "团队任务" in str(reply.content)
